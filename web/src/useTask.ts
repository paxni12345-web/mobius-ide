import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { streamTaskEvents, type MobiusEvent, type TaskStatus, type TaskStreamHandle } from "./api.ts";
import { detectPlatform } from "./platform.ts";

export interface ChatMessage {
  seq: number;
  role: "user" | "assistant" | "system" | "tool";
  text: string;
  isError?: boolean;
}

export interface PlanStep {
  title: string;
  status: "todo" | "doing" | "done";
}

export interface PendingApproval {
  call_id: string;
  tool: string;
  input: Record<string, unknown>;
}

export interface ArtifactSummary {
  id: string;
  name: string;
  mime: string;
  size: number;
}

export interface TaskViewState {
  lastSeq: number;
  status: TaskStatus;
  messages: ChatMessage[];
  plan: PlanStep[];
  pendingApprovals: PendingApproval[];
  terminalLines: string[];
  artifacts: ArtifactSummary[];
  tokens: number;
  seconds: number;
  screenUrl: string;
  screenVersion: number;
}

export function initialTaskViewState(status: TaskStatus = "QUEUED"): TaskViewState {
  return {
    lastSeq: 0,
    status,
    messages: [],
    plan: [],
    pendingApprovals: [],
    terminalLines: [],
    artifacts: [],
    tokens: 0,
    seconds: 0,
    screenUrl: "",
    screenVersion: 0,
  };
}

/**
 * Pure event reducer — skips duplicate or out-of-order seqs so replaying events
 * always produces the exact same state (spec 15 & spec 16 #6).
 */
export function taskReducer(state: TaskViewState, event: MobiusEvent): TaskViewState {
  if (event.seq <= state.lastSeq) {
    return state;
  }

  const next: TaskViewState = {
    ...state,
    lastSeq: event.seq,
    messages: state.messages,
    plan: state.plan,
    pendingApprovals: state.pendingApprovals,
    terminalLines: state.terminalLines,
    artifacts: state.artifacts,
  };

  const p = event.payload;
  switch (event.type) {
    case "user_message": {
      next.messages = [
        ...state.messages,
        { seq: event.seq, role: "user", text: String(p.text ?? "") },
      ];
      break;
    }
    case "system_note": {
      next.messages = [
        ...state.messages,
        { seq: event.seq, role: "system", text: String(p.text ?? "") },
      ];
      break;
    }
    case "model_response": {
      const blocks = Array.isArray(p.blocks) ? p.blocks : [];
      const textParts: string[] = [];
      const toolNotes: string[] = [];
      for (const raw of blocks) {
        if (!raw || typeof raw !== "object") continue;
        const b = raw as Record<string, unknown>;
        if (b.type === "text" && b.text) {
          textParts.push(String(b.text));
        } else if (b.type === "tool_use") {
          toolNotes.push(`$ ${String(b.name ?? "")} ${JSON.stringify(b.input ?? {})}`);
        }
      }
      if (textParts.length > 0) {
        next.messages = [
          ...state.messages,
          { seq: event.seq, role: "assistant", text: textParts.join("\n") },
        ];
      }
      if (toolNotes.length > 0) {
        next.terminalLines = [...state.terminalLines, ...toolNotes];
      }
      const usage = (p.usage ?? {}) as Record<string, unknown>;
      next.tokens = state.tokens + Number(usage.input_tokens ?? 0) + Number(usage.output_tokens ?? 0);
      next.seconds = state.seconds + Number(p.seconds ?? 0);
      break;
    }
    case "tool_result": {
      const content = String(p.content ?? "");
      const isErr = Boolean(p.is_error);
      next.terminalLines = [
        ...state.terminalLines,
        `${isErr ? "[ERR]" : "[OK]"} ${content.slice(0, 600)}`,
      ];
      break;
    }
    case "plan_updated": {
      const rawSteps = Array.isArray(p.steps) ? p.steps : [];
      next.plan = rawSteps.map((s) => {
        const obj = (s ?? {}) as Record<string, unknown>;
        const st = obj.status === "doing" || obj.status === "done" ? obj.status : "todo";
        return { title: String(obj.title ?? ""), status: st };
      });
      break;
    }
    case "approval_requested": {
      const callId = String(p.call_id ?? "");
      if (!state.pendingApprovals.some((a) => a.call_id === callId)) {
        next.pendingApprovals = [
          ...state.pendingApprovals,
          {
            call_id: callId,
            tool: String(p.tool ?? ""),
            input: (p.input ?? {}) as Record<string, unknown>,
          },
        ];
      }
      break;
    }
    case "approval_decided": {
      const callId = String(p.call_id ?? "");
      next.pendingApprovals = state.pendingApprovals.filter((a) => a.call_id !== callId);
      next.messages = [
        ...state.messages,
        {
          seq: event.seq,
          role: "system",
          text: `${Boolean(p.approved) ? "อนุมัติแล้ว" : "ปฏิเสธแล้ว"}: ${callId}${p.reason ? ` (${String(p.reason)})` : ""}`,
        },
      ];
      break;
    }
    case "status_changed": {
      const st = String(p.status ?? state.status) as TaskStatus;
      next.status = st;
      break;
    }
    case "verification": {
      const passed = Boolean(p.passed);
      next.terminalLines = [
        ...state.terminalLines,
        `[VERIFY] ${passed ? "PASSED" : "FAILED"} ${JSON.stringify(p.checks ?? [])}`,
      ];
      break;
    }
    case "context_compacted": {
      const usage = (p.usage ?? {}) as Record<string, unknown>;
      next.tokens = state.tokens + Number(usage.input_tokens ?? 0) + Number(usage.output_tokens ?? 0);
      next.terminalLines = [...state.terminalLines, `[COMPACT] upto seq=${String(p.upto_seq ?? 0)}`];
      break;
    }
    case "screen_updated": {
      next.screenUrl = String(p.url ?? "");
      next.screenVersion = state.screenVersion + 1;
      break;
    }
    case "artifact_created": {
      const art: ArtifactSummary = {
        id: String(p.id ?? ""),
        name: String(p.name ?? ""),
        mime: String(p.mime ?? ""),
        size: Number(p.size ?? 0),
      };
      next.artifacts = [...state.artifacts, art];
      next.messages = [
        ...state.messages,
        { seq: event.seq, role: "system", text: `สร้างไฟล์ส่งมอบ: ${art.name}` },
      ];
      break;
    }
    default:
      break;
  }
  return next;
}

type ReducerAction =
  | { type: "reset"; status: TaskStatus }
  | { type: "event"; event: MobiusEvent };

function reducerWrapper(state: TaskViewState, action: ReducerAction): TaskViewState {
  if (action.type === "reset") return initialTaskViewState(action.status);
  return taskReducer(state, action.event);
}

export function useTask(taskId: string | null, initialStatus: TaskStatus = "QUEUED") {
  const [state, dispatch] = useReducer(reducerWrapper, initialStatus, initialTaskViewState);
  const [connection, setConnection] = useState<"idle" | "connecting" | "open" | "reconnecting">(
    "idle"
  );
  const handleRef = useRef<TaskStreamHandle | null>(null);

  const reconnect = useCallback(() => {
    handleRef.current?.reconnectNow();
  }, []);

  useEffect(() => {
    if (!taskId) {
      handleRef.current = null;
      dispatch({ type: "reset", status: "QUEUED" });
      setConnection("idle");
      return;
    }
    dispatch({ type: "reset", status: initialStatus });
    const handle = streamTaskEvents(
      taskId,
      0,
      (event) => dispatch({ type: "event", event }),
      (status) => setConnection(status)
    );
    handleRef.current = handle;

    const onVisibility = () => {
      if (document.visibilityState === "visible") {
        handle.reconnectNow();
      }
    };
    const onOnline = () => handle.reconnectNow();
    const onPageShow = (e: PageTransitionEvent) => {
      if (e.persisted) {
        handle.reconnectNow();
      }
    };

    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("online", onOnline);
    window.addEventListener("pageshow", onPageShow);

    let removeAppState: (() => void) | undefined;
    if (detectPlatform() === "android") {
      void import("@capacitor/app")
        .then(({ App: CapApp }) =>
          CapApp.addListener("appStateChange", ({ isActive }) => {
            if (isActive) {
              handle.reconnectNow();
            }
          })
        )
        .then((listener) => {
          removeAppState = () => void listener.remove();
        })
        .catch(() => undefined);
    }

    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("online", onOnline);
      window.removeEventListener("pageshow", onPageShow);
      removeAppState?.();
      handle.stop();
      if (handleRef.current === handle) {
        handleRef.current = null;
      }
    };
  }, [taskId]);

  return { state, connection, reconnect };
}
