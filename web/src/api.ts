// Cookie-authenticated API client + fetch-stream SSE reader (specs 15, 18, 19, 21).
// No API key is stored in browser storage; authentication uses HttpOnly cookies via Google OIDC.
import { apiUrl, getServerUrl } from "./platform.ts";

export type TaskStatus =
  | "QUEUED"
  | "RUNNING"
  | "WAITING_USER"
  | "WAITING_CHILDREN"
  | "PAUSED"
  | "DONE"
  | "FAILED"
  | "CANCELLED";

export interface Task {
  id: string;
  goal: string;
  status: TaskStatus;
  last_seq: number;
  created_at: string;
  parent_id: string | null;
  parent_call_id: string | null;
  role: string;
  tokens_used: number;
  takeover: boolean;
}

export interface MobiusEvent {
  task_id: string;
  seq: number;
  type: string;
  payload: Record<string, unknown>;
  ts: string;
}

export interface TreeEntry {
  path: string;
  type: "dir" | "file";
  size: number;
}

export interface Artifact {
  id: string;
  task_id: string;
  name: string;
  mime: string;
  size: number;
  sha256: string;
  created_at: string;
}

export interface MemoryItem {
  id: string;
  user_id: string;
  text: string;
  source_task_id: string | null;
  created_at: string;
}

export interface MeResponse {
  id: string;
  email: string;
  role: "user" | "admin";
  credits: number;
  created_at: string;
}

export interface LedgerEntry {
  id: number;
  delta: number;
  kind: string;
  ref: string;
  ts: string;
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const resp = await fetch(apiUrl(path), {
    ...init,
    headers,
    credentials: "include",
  });
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const data = (await resp.json()) as { detail?: string };
      if (data.detail) detail = data.detail;
    } catch {
      // ignore non-JSON body
    }
    throw new ApiError(resp.status, detail);
  }
  if (resp.status === 204) {
    return undefined as T;
  }
  return (await resp.json()) as T;
}

export const api = {
  getMe: () => request<MeResponse>("/v1/me"),
  exportMe: () => request<Record<string, unknown>>("/v1/me/export"),
  deleteMe: () => request<{ deleted: boolean }>("/v1/me", { method: "DELETE" }),
  logout: () => request<{ ok: boolean }>("/auth/logout", { method: "POST" }),

  listTasks: (limit = 50) => request<Task[]>(`/v1/tasks?limit=${limit}`),
  getTask: (id: string) => request<Task>(`/v1/tasks/${id}`),
  createTask: (goal: string) =>
    request<Task>("/v1/tasks", { method: "POST", body: JSON.stringify({ goal }) }),
  postMessage: (id: string, text: string) =>
    request<{ accepted: boolean }>(`/v1/tasks/${id}/messages`, {
      method: "POST",
      body: JSON.stringify({ text }),
    }),
  decideApproval: (id: string, callId: string, approved: boolean, reason = "") =>
    request<{ accepted: boolean }>(`/v1/tasks/${id}/approvals/${encodeURIComponent(callId)}`, {
      method: "POST",
      body: JSON.stringify({ approved, reason }),
    }),
  pauseTask: (id: string) => request(`/v1/tasks/${id}/pause`, { method: "POST" }),
  resumeTask: (id: string) => request(`/v1/tasks/${id}/resume`, { method: "POST" }),
  cancelTask: (id: string) => request(`/v1/tasks/${id}/cancel`, { method: "POST" }),

  getTree: (id: string, path = ".") =>
    request<TreeEntry[]>(`/v1/tasks/${id}/tree?path=${encodeURIComponent(path)}`),
  readFile: (id: string, path: string) =>
    request<{ content: string; sha256: string }>(
      `/v1/tasks/${id}/file?path=${encodeURIComponent(path)}`
    ),
  writeFile: (id: string, path: string, content: string, base_sha256: string) =>
    request<{ sha256: string }>(`/v1/tasks/${id}/file`, {
      method: "PUT",
      body: JSON.stringify({ path, content, base_sha256 }),
    }),
  uploadFile: (id: string, file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return request<{ path: string; name: string; size: number }>(`/v1/tasks/${id}/files`, {
      method: "POST",
      body: fd,
    });
  },
  listArtifacts: (id: string) => request<Artifact[]>(`/v1/tasks/${id}/artifacts`),
  listChildren: (id: string) => request<Task[]>(`/v1/tasks/${id}/children`),

  startTakeover: (id: string) => request<Task>(`/v1/tasks/${id}/takeover`, { method: "POST" }),
  releaseTakeover: (id: string) => request<Task>(`/v1/tasks/${id}/release`, { method: "POST" }),
  browserInput: (
    id: string,
    payload: { type: "click" | "text" | "key"; x?: number; y?: number; text?: string; key?: string }
  ) =>
    request<{ ok: boolean }>(`/v1/tasks/${id}/browser/input`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  listMemories: () => request<MemoryItem[]>("/v1/memories"),
  deleteMemory: (id: string) => request<void>(`/v1/memories/${id}`, { method: "DELETE" }),

  getBalance: () => request<{ credits: number }>("/v1/billing/balance"),
  getLedger: () => request<LedgerEntry[]>("/v1/billing/ledger"),
  createCheckout: (pack: string) =>
    request<{ url: string }>("/v1/billing/checkout", {
      method: "POST",
      body: JSON.stringify({ pack }),
    }),
  checkHealth: async (baseUrl?: string): Promise<{ ok: boolean; status?: number; error?: string }> => {
    const clean = (baseUrl ?? getServerUrl()).replace(/\/+$/, "");
    const target = clean ? `${clean}/healthz` : apiUrl("/healthz");
    try {
      const resp = await fetch(target, { credentials: "include" });
      return { ok: resp.ok, status: resp.status };
    } catch (err) {
      return { ok: false, error: err instanceof Error ? err.message : "Network error" };
    }
  },
};

export interface TaskStreamHandle {
  stop: () => void;
  reconnectNow: () => void;
  getLastSeq: () => number;
}

export function streamTaskEvents(
  taskId: string,
  initialAfter: number,
  onEvent: (ev: MobiusEvent) => void,
  onStatus: (state: "connecting" | "open" | "reconnecting") => void,
  fetchImpl: typeof fetch = fetch
): TaskStreamHandle {
  let disposed = false;
  let lastSeq = initialAfter;
  let controller: AbortController | null = null;
  let retryTimer: ReturnType<typeof setTimeout> | null = null;
  let wakeRetry: (() => void) | null = null;
  let delayMs = 500;

  async function loop(): Promise<void> {
    while (!disposed) {
      controller = new AbortController();
      onStatus(lastSeq === initialAfter ? "connecting" : "reconnecting");
      try {
        const resp = await fetchImpl(apiUrl(`/v1/tasks/${taskId}/events?after=${lastSeq}`), {
          credentials: "include",
          headers: {
            Accept: "text/event-stream",
            "Last-Event-ID": String(lastSeq),
          },
          signal: controller.signal,
        });
        if (!resp.ok || !resp.body) {
          throw new Error(`SSE HTTP ${resp.status}`);
        }
        onStatus("open");
        delayMs = 500;
        const reader = resp.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";

        while (!disposed) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split("\n\n");
          buffer = frames.pop() ?? "";
          for (const frame of frames) {
            if (!frame.trim() || frame.startsWith(":")) continue;
            const dataLines: string[] = [];
            for (const line of frame.split("\n")) {
              if (line.startsWith("data:")) {
                dataLines.push(line.slice(5).trimStart());
              }
            }
            if (!dataLines.length) continue;
            const ev = JSON.parse(dataLines.join("\n")) as MobiusEvent;
            if (ev.seq > lastSeq) {
              lastSeq = ev.seq;
              onEvent(ev);
            }
          }
        }
      } catch {
        if (disposed) return;
      }
      if (!disposed) {
        onStatus("reconnecting");
        await new Promise<void>((resolve) => {
          wakeRetry = resolve;
          retryTimer = setTimeout(() => {
            retryTimer = null;
            wakeRetry = null;
            resolve();
          }, delayMs);
        });
        delayMs = Math.min(delayMs * 2, 5000);
      }
    }
  }

  void loop();
  return {
    stop: () => {
      disposed = true;
      if (retryTimer !== null) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
      if (wakeRetry !== null) {
        const wake = wakeRetry;
        wakeRetry = null;
        wake();
      }
      controller?.abort();
    },
    reconnectNow: () => {
      if (disposed) return;
      delayMs = 500;
      if (retryTimer !== null) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
      if (wakeRetry !== null) {
        const wake = wakeRetry;
        wakeRetry = null;
        wake();
      }
      controller?.abort();
    },
    getLastSeq: () => lastSeq,
  };
}
