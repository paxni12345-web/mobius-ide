import { useEffect, useState } from "react";
import { api, type Task } from "../api";

interface Props {
  taskId: string | null;
}

export function Agents({ taskId }: Props) {
  const [children, setChildren] = useState<Task[]>([]);

  useEffect(() => {
    if (!taskId) {
      setChildren([]);
      return;
    }
    let cancelled = false;
    api
      .listChildren(taskId)
      .then((list) => {
        if (!cancelled) setChildren(list);
      })
      .catch(() => {
        if (!cancelled) setChildren([]);
      });
    return () => {
      cancelled = true;
    };
  }, [taskId]);

  if (children.length === 0) {
    return <div style={{ color: "var(--muted)", fontSize: 12 }}>ยังไม่มี agent ย่อย</div>;
  }
  return (
    <div>
      {children.map((c) => (
        <div
          key={c.id}
          style={{
            display: "flex",
            justifyContent: "space-between",
            padding: "5px 0",
            borderBottom: "1px solid var(--border)",
            gap: 8,
          }}
        >
          <span>
            <strong>{c.role}</strong> — {c.goal.slice(0, 80)}
          </span>
          <span className={`badge ${c.status}`}>{c.status}</span>
        </div>
      ))}
    </div>
  );
}
