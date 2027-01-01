import { useEffect, useState } from "react";
import { api, type MemoryItem } from "./api";

export function MemoriesTab() {
  const [items, setItems] = useState<MemoryItem[]>([]);
  const [error, setError] = useState("");

  async function refresh() {
    try {
      setItems(await api.listMemories());
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load memories");
    }
  }

  useEffect(() => {
    void refresh();
  }, []);

  async function remove(id: string) {
    await api.deleteMemory(id);
    setItems((prev) => prev.filter((m) => m.id !== id));
  }

  return (
    <div className="pane">
      <div className="pane-header">
        <span>Memories</span>
        <button type="button" onClick={() => void refresh()}>
          ↻
        </button>
      </div>
      <div className="pane-body">
        {error && <div style={{ color: "var(--err)", fontSize: 12 }}>{error}</div>}
        {items.length === 0 ? (
          <div style={{ color: "var(--muted)", fontSize: 12 }}>ยังไม่มีข้อมูลจำระยะยาว</div>
        ) : (
          items.map((m) => (
            <div
              key={m.id}
              style={{
                background: "var(--bg-elev)",
                border: "1px solid var(--border)",
                borderRadius: 6,
                padding: 8,
                marginBottom: 8,
              }}
            >
              <div style={{ whiteSpace: "pre-wrap", marginBottom: 6 }}>{m.text}</div>
              <button type="button" className="danger" onClick={() => void remove(m.id)}>
                ลบ
              </button>
            </div>
          ))
        )}
      </div>
    </div>
  );
}
