import { useState } from "react";
import type { Task } from "./api";

interface Props {
  tasks: Task[];
  selectedId: string | null;
  onSelect: (task: Task) => void;
  onCreate: (goal: string) => Promise<void>;
}

export function TaskList({ tasks, selectedId, onSelect, onCreate }: Props) {
  const [goal, setGoal] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit() {
    const trimmed = goal.trim();
    if (!trimmed || busy) return;
    setBusy(true);
    try {
      await onCreate(trimmed);
      setGoal("");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="pane">
      <div className="pane-header">
        <span>Tasks</span>
      </div>
      <div className="pane-body">
        <div style={{ display: "flex", gap: 6, marginBottom: 10 }}>
          <input
            placeholder="สั่งงานใหม่..."
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void submit();
            }}
            style={{ flex: 1, minWidth: 0 }}
          />
          <button type="button" className="primary" onClick={() => void submit()} disabled={busy}>
            +
          </button>
        </div>
        {tasks.length === 0 ? (
          <div style={{ color: "var(--muted)", fontSize: 12 }}>ยังไม่มีงาน</div>
        ) : (
          tasks.map((t) => (
            <button
              key={t.id}
              type="button"
              className={`list-item ${selectedId === t.id ? "active" : ""}`}
              onClick={() => onSelect(t)}
            >
              <div style={{ display: "flex", justifyContent: "space-between", gap: 6, width: "100%" }}>
                <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {t.goal}
                </span>
                <span className={`badge ${t.status}`}>{t.status}</span>
              </div>
            </button>
          ))
        )}
      </div>
    </div>
  );
}
