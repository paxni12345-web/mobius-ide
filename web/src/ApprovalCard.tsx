import { useState } from "react";
import { apiUrl } from "./platform";
import type { PendingApproval } from "./useTask";

interface Props {
  taskId: string;
  approval: PendingApproval;
  onDecide: (callId: string, approved: boolean, reason: string) => Promise<void>;
}

export function ApprovalCard({ taskId, approval, onDecide }: Props) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  const url = typeof approval.input.url === "string" ? approval.input.url : "";
  const element = approval.input.element as { role?: string; name?: string } | undefined;
  const isBrowser = approval.tool.startsWith("browser_");

  async function decide(approved: boolean) {
    setBusy(true);
    try {
      await onDecide(approval.call_id, approved, reason);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="approval-card">
      <div style={{ fontWeight: 600, color: "var(--warn)", marginBottom: 4 }}>
        รออนุมัติ: {approval.tool}
      </div>
      {url && <div style={{ fontSize: 12, marginBottom: 4 }}>URL: {url}</div>}
      {element && (
        <div style={{ fontSize: 12, marginBottom: 4 }}>
          Element: {element.role || "unknown"} — {element.name || "(no label)"}
        </div>
      )}
      {!isBrowser && (
        <pre className="terminal-pre" style={{ marginBottom: 6 }}>
          {JSON.stringify(approval.input, null, 2)}
        </pre>
      )}
      {isBrowser && (
        <img
          src={apiUrl(`/v1/tasks/${taskId}/screen?ts=${approval.call_id}`)}
          alt="Approval screen preview"
        />
      )}
      <input
        placeholder="เหตุผล (ถ้ามี)"
        value={reason}
        onChange={(e) => setReason(e.target.value)}
        style={{ width: "100%", marginBottom: 6 }}
      />
      <div style={{ display: "flex", gap: 6 }}>
        <button type="button" className="primary" disabled={busy} onClick={() => void decide(true)}>
          อนุมัติ
        </button>
        <button type="button" className="danger" disabled={busy} onClick={() => void decide(false)}>
          ปฏิเสธ
        </button>
      </div>
    </div>
  );
}
