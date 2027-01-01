import Editor from "@monaco-editor/react";
import { useEffect, useState } from "react";
import { api, ApiError } from "../api";

interface Props {
  taskId: string;
  path: string;
  saveSignal: number;
}

function guessLanguage(path: string): string {
  const ext = path.split(".").pop()?.toLowerCase() ?? "";
  if (ext === "py") return "python";
  if (ext === "ts" || ext === "tsx") return "typescript";
  if (ext === "js" || ext === "jsx") return "javascript";
  if (ext === "json") return "json";
  if (ext === "md") return "markdown";
  if (ext === "html" || ext === "htm") return "html";
  if (ext === "css") return "css";
  if (ext === "sql") return "sql";
  if (ext === "sh") return "shell";
  return "plaintext";
}

export function CodeView({ taskId, path, saveSignal }: Props) {
  const [content, setContent] = useState("");
  const [baseSha, setBaseSha] = useState("");
  const [dirty, setDirty] = useState(false);
  const [status, setStatus] = useState("");

  useEffect(() => {
    let cancelled = false;
    api
      .readFile(taskId, path)
      .then((res) => {
        if (!cancelled) {
          setContent(res.content);
          setBaseSha(res.sha256);
          setDirty(false);
          setStatus("");
        }
      })
      .catch((err) => {
        if (!cancelled) setStatus(err instanceof Error ? err.message : "Failed to load file");
      });
    return () => {
      cancelled = true;
    };
  }, [taskId, path]);

  async function save() {
    if (!baseSha) return;
    try {
      const res = await api.writeFile(taskId, path, content, baseSha);
      setBaseSha(res.sha256);
      setDirty(false);
      setStatus("บันทึกแล้ว");
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setStatus(`Conflict (409): ${err.message}`);
      } else {
        setStatus(err instanceof Error ? err.message : "Save failed");
      }
    }
  }

  useEffect(() => {
    if (saveSignal > 0 && dirty) {
      void save();
    }
  }, [saveSignal]);

  return (
    <div style={{ height: "100%", display: "flex", flexDirection: "column" }}>
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          padding: "4px 10px",
          borderBottom: "1px solid var(--border)",
          fontSize: 12,
        }}
      >
        <span>
          {path} {dirty ? "●" : ""}
        </span>
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          {status && (
            <span style={{ color: status.startsWith("Conflict") ? "var(--err)" : "var(--ok)" }}>
              {status}
            </span>
          )}
          <button type="button" onClick={() => void save()} disabled={!dirty}>
            บันทึก (Ctrl+S)
          </button>
        </div>
      </div>
      <div style={{ flex: 1, minHeight: 0 }}>
        <Editor
          theme="vs-dark"
          language={guessLanguage(path)}
          value={content}
          onChange={(val) => {
            setContent(val ?? "");
            setDirty(true);
          }}
          options={{ fontSize: 13, minimap: { enabled: false }, automaticLayout: true }}
        />
      </div>
    </div>
  );
}
