import { useEffect, useState } from "react";
import { api, type Artifact, type TreeEntry } from "./api";

interface Props {
  taskId: string | null;
  artifacts: Artifact[];
  onOpenFile: (path: string) => void;
  onOpenArtifact: (artifact: Artifact) => void;
}

export function Explorer({ taskId, artifacts, onOpenFile, onOpenArtifact }: Props) {
  const [entries, setEntries] = useState<TreeEntry[]>([]);
  const [cwd, setCwd] = useState(".");
  const [error, setError] = useState("");

  useEffect(() => {
    if (!taskId) {
      setEntries([]);
      return;
    }
    let cancelled = false;
    api
      .getTree(taskId, cwd)
      .then((list) => {
        if (!cancelled) {
          setEntries(list);
          setError("");
        }
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "Failed to load files");
      });
    return () => {
      cancelled = true;
    };
  }, [taskId, cwd]);

  return (
    <div className="pane">
      <div className="pane-header">
        <span>Explorer</span>
        {cwd !== "." && (
          <button
            type="button"
            onClick={() => {
              const parts = cwd.split("/");
              parts.pop();
              setCwd(parts.length ? parts.join("/") : ".");
            }}
          >
            ↑
          </button>
        )}
      </div>
      <div className="pane-body">
        {!taskId ? (
          <div style={{ color: "var(--muted)", fontSize: 12 }}>เลือกงานเพื่อดูไฟล์</div>
        ) : (
          <>
            {error && <div style={{ color: "var(--err)", fontSize: 12 }}>{error}</div>}
            <div style={{ color: "var(--muted)", fontSize: 11, marginBottom: 6 }}>/workspace/{cwd}</div>
            {entries.map((entry) => (
              <button
                key={entry.path}
                type="button"
                className="list-item"
                onClick={() => {
                  if (entry.type === "dir") setCwd(entry.path);
                  else onOpenFile(entry.path);
                }}
              >
                <span>
                  {entry.type === "dir" ? "📂 " : "📄 "}
                  {entry.path.split("/").pop()}
                </span>
              </button>
            ))}

            {artifacts.length > 0 && (
              <div style={{ marginTop: 14 }}>
                <div style={{ fontSize: 11, color: "var(--muted)", marginBottom: 6, fontWeight: 600 }}>
                  ARTIFACTS
                </div>
                {artifacts.map((art) => (
                  <button
                    key={art.id}
                    type="button"
                    className="list-item"
                    onClick={() => onOpenArtifact(art)}
                  >
                    <span>📦 {art.name}</span>
                    <span style={{ fontSize: 11, color: "var(--muted)" }}>
                      {(art.size / 1024).toFixed(1)} KB
                    </span>
                  </button>
                ))}
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}
