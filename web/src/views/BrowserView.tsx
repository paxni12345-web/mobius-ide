import { useEffect, useState, type MouseEvent } from "react";
import { api, type TaskStatus } from "../api";
import { apiUrl } from "../platform";

interface Props {
  taskId: string;
  taskStatus: TaskStatus;
  takeover: boolean;
  screenUrl: string;
  onTakeoverChange: (enabled: boolean) => void;
}

const VIEWPORT_W = 1280;
const VIEWPORT_H = 800;

export function BrowserView({
  taskId,
  taskStatus,
  takeover,
  screenUrl,
  onTakeoverChange,
}: Props) {
  const [tick, setTick] = useState(0);
  const [textInput, setTextInput] = useState("");
  const [error, setError] = useState("");

  // Spec 17: refresh live screenshot every 1 second while viewing browser.
  useEffect(() => {
    const id = setInterval(() => setTick((t) => t + 1), 1000);
    return () => clearInterval(id);
  }, []);

  async function toggleTakeover() {
    setError("");
    try {
      if (takeover) {
        await api.releaseTakeover(taskId);
        onTakeoverChange(false);
      } else {
        await api.startTakeover(taskId);
        onTakeoverChange(true);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Takeover failed");
    }
  }

  async function handleImageClick(e: MouseEvent<HTMLImageElement>) {
    if (!takeover) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const x = ((e.clientX - rect.left) / rect.width) * VIEWPORT_W;
    const y = ((e.clientY - rect.top) / rect.height) * VIEWPORT_H;
    try {
      await api.browserInput(taskId, { type: "click", x: Math.round(x), y: Math.round(y) });
      setTick((t) => t + 1);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Click failed");
    }
  }

  async function sendText() {
    if (!takeover || !textInput) return;
    const value = textInput;
    setTextInput("");
    try {
      await api.browserInput(taskId, { type: "text", text: value });
      setTick((t) => t + 1);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Input failed");
    }
  }

  async function sendEnter() {
    if (!takeover) return;
    await api.browserInput(taskId, { type: "key", key: "Enter" });
    setTick((t) => t + 1);
  }

  const canStartTakeover = taskStatus === "WAITING_USER" || taskStatus === "PAUSED";

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%" }}>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "6px 10px",
          borderBottom: "1px solid var(--border)",
          gap: 8,
        }}
      >
        <span style={{ color: "var(--muted)", fontSize: 12, overflow: "hidden", textOverflow: "ellipsis" }}>
          {screenUrl || "about:blank"}
        </span>
        <button
          type="button"
          className={takeover ? "danger" : "primary"}
          disabled={!takeover && !canStartTakeover}
          onClick={() => void toggleTakeover()}
        >
          {takeover ? "คืนการควบคุม (Release)" : "เข้าควบคุมเบราว์เซอร์ (Takeover)"}
        </button>
      </div>
      {error && <div style={{ color: "var(--err)", padding: "4px 10px", fontSize: 12 }}>{error}</div>}
      <div style={{ flex: 1, overflow: "auto", padding: 10, display: "flex", justifyContent: "center" }}>
        <img
          src={apiUrl(`/v1/tasks/${taskId}/screen?t=${tick}`)}
          alt="Live browser view"
          onClick={(e) => void handleImageClick(e)}
          style={{
            maxWidth: "100%",
            height: "auto",
            borderRadius: 6,
            border: takeover ? "2px solid var(--warn)" : "1px solid var(--border)",
            cursor: takeover ? "crosshair" : "default",
            alignSelf: "flex-start",
          }}
        />
      </div>
      {takeover && (
        <div style={{ display: "flex", gap: 6, padding: 8, borderTop: "1px solid var(--border)" }}>
          <input
            type="password"
            placeholder="พิมพ์ข้อความหรือรหัสผ่าน (ไม่ถูกบันทึกใน DB)"
            value={textInput}
            onChange={(e) => setTextInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void sendText();
            }}
            style={{ flex: 1 }}
          />
          <button type="button" onClick={() => void sendText()}>
            ส่งข้อความ
          </button>
          <button type="button" onClick={() => void sendEnter()}>
            Enter
          </button>
        </div>
      )}
    </div>
  );
}
