import type { Artifact, TaskStatus } from "./api";
import { BrowserView } from "./views/BrowserView";
import { CodeView } from "./views/CodeView";
import { DocumentPreview } from "./views/DocumentPreview";
import { SheetPreview } from "./views/SheetPreview";
import { SlidesPreview } from "./views/SlidesPreview";

export type EditorTab =
  | { id: string; kind: "code"; title: string; path: string }
  | { id: string; kind: "artifact"; title: string; artifact: Artifact }
  | { id: string; kind: "browser"; title: string };

interface Props {
  taskId: string | null;
  taskStatus: TaskStatus;
  takeover: boolean;
  screenUrl: string;
  tabs: EditorTab[];
  activeTabId: string;
  saveSignal: number;
  onSelectTab: (id: string) => void;
  onCloseTab: (id: string) => void;
  onTakeoverChange: (enabled: boolean) => void;
  onQuickOpen?: () => void;
}

export function EditorTabs({
  taskId,
  taskStatus,
  takeover,
  screenUrl,
  tabs,
  activeTabId,
  saveSignal,
  onSelectTab,
  onCloseTab,
  onTakeoverChange,
  onQuickOpen,
}: Props) {
  const active = tabs.find((t) => t.id === activeTabId) ?? tabs[0];

  return (
    <div className="pane">
      <div className="tabs">
        {tabs.map((tab) => (
          <div
            key={tab.id}
            className={`tab ${active?.id === tab.id ? "active" : ""}`}
            style={{ display: "flex", alignItems: "center", gap: 4, cursor: "pointer" }}
            onClick={() => onSelectTab(tab.id)}
          >
            <span>{tab.title}</span>
            {tab.kind !== "browser" && (
              <button
                type="button"
                className="tab-close"
                aria-label={`ปิดแท็บ ${tab.title}`}
                onClick={(e) => {
                  e.stopPropagation();
                  onCloseTab(tab.id);
                }}
              >
                ×
              </button>
            )}
          </div>
        ))}
      </div>
      <div style={{ flex: 1, minHeight: 0, overflow: "hidden" }}>
        {!taskId || !active ? (
          <div
            style={{
              padding: 24,
              color: "var(--muted)",
              display: "flex",
              flexDirection: "column",
              alignItems: "flex-start",
              gap: 12,
            }}
          >
            <div>เปิดไฟล์จาก Explorer (หรือกดปุ่มด้านล่าง / Ctrl+P) เพื่อแก้ไขโค้ดและดูตัวอย่าง</div>
            {onQuickOpen && (
              <button type="button" onClick={onQuickOpen}>
                📂 เปิดไฟล์ (Ctrl+P)
              </button>
            )}
          </div>
        ) : active.kind === "browser" ? (
          <BrowserView
            taskId={taskId}
            taskStatus={taskStatus}
            takeover={takeover}
            screenUrl={screenUrl}
            onTakeoverChange={onTakeoverChange}
          />
        ) : active.kind === "code" ? (
          <CodeView taskId={taskId} path={active.path} saveSignal={saveSignal} />
        ) : active.artifact.name.toLowerCase().endsWith(".pptx") ? (
          <SlidesPreview artifact={active.artifact} />
        ) : active.artifact.name.toLowerCase().endsWith(".xlsx") ? (
          <SheetPreview artifact={active.artifact} />
        ) : (
          <DocumentPreview artifact={active.artifact} />
        )}
      </div>
    </div>
  );
}
