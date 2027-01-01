import { useEffect, useState } from "react";
import { Panel, PanelGroup, PanelResizeHandle } from "react-resizable-panels";
import { ActivityBar, type ActivityTab } from "./ActivityBar";
import { AgentChat } from "./AgentChat";
import { api, ApiError, type Artifact, type MeResponse, type Task } from "./api";
import { BillingView } from "./BillingView";
import { EditorTabs, type EditorTab } from "./EditorTabs";
import { Explorer } from "./Explorer";
import { MemoriesTab } from "./MemoriesTab";
import { Agents } from "./panels/Agents";
import { Plan } from "./panels/Plan";
import { Terminal } from "./panels/Terminal";
import { StatusBar } from "./StatusBar";
import { TaskList } from "./TaskList";
import { useTask } from "./useTask";

type BottomTab = "plan" | "terminal" | "agents";
type MobilePane = "sidebar" | "editor" | "panel" | "chat";

const DEFAULT_BROWSER_TAB: EditorTab = { id: "browser", kind: "browser", title: "Browser สด" };

export function App() {
  const [me, setMe] = useState<MeResponse | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [selectedTask, setSelectedTask] = useState<Task | null>(null);
  const [activityTab, setActivityTab] = useState<ActivityTab>("tasks");
  const [bottomTab, setBottomTab] = useState<BottomTab>("plan");
  const [mobilePane, setMobilePane] = useState<MobilePane>("chat");
  const [tabs, setTabs] = useState<EditorTab[]>([DEFAULT_BROWSER_TAB]);
  const [activeTabId, setActiveTabId] = useState("browser");
  const [artifacts, setArtifacts] = useState<Artifact[]>([]);
  const [saveSignal, setSaveSignal] = useState(0);
  const [quickOpen, setQuickOpen] = useState(false);
  const [quickQuery, setQuickQuery] = useState("");
  const [takeover, setTakeover] = useState(false);
  const [credits, setCredits] = useState(0);

  const { state, connection } = useTask(selectedTask?.id ?? null, selectedTask?.status ?? "QUEUED");

  useEffect(() => {
    api
      .getMe()
      .then((profile) => {
        setMe(profile);
        setCredits(profile.credits);
        return api.listTasks();
      })
      .then((list) => {
        setTasks(list);
        if (list.length > 0) {
          setSelectedTask(list[0]);
          setTakeover(list[0].takeover);
        }
      })
      .catch((err) => {
        if (err instanceof ApiError && err.status === 401) {
          setMe(null);
        }
      })
      .finally(() => setAuthChecked(true));
  }, []);

  useEffect(() => {
    if (!selectedTask) {
      setArtifacts([]);
      return;
    }
    api
      .listArtifacts(selectedTask.id)
      .then(setArtifacts)
      .catch(() => setArtifacts([]));
  }, [selectedTask?.id, state.artifacts.length]);

  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "p") {
        e.preventDefault();
        setQuickOpen((v) => !v);
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        setSaveSignal((s) => s + 1);
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  async function handleCreateTask(goal: string) {
    const task = await api.createTask(goal);
    setTasks((prev) => [task, ...prev]);
    setSelectedTask(task);
    setTakeover(task.takeover);
    setMobilePane("chat");
  }

  function openCodeFile(path: string) {
    const id = `file:${path}`;
    setTabs((prev) => (prev.some((t) => t.id === id) ? prev : [...prev, { id, kind: "code", title: path.split("/").pop() || path, path }]));
    setActiveTabId(id);
    setMobilePane("editor");
  }

  function openArtifact(artifact: Artifact) {
    const id = `art:${artifact.id}`;
    setTabs((prev) =>
      prev.some((t) => t.id === id) ? prev : [...prev, { id, kind: "artifact", title: artifact.name, artifact }]
    );
    setActiveTabId(id);
    setMobilePane("editor");
  }

  function closeTab(id: string) {
    setTabs((prev) => prev.filter((t) => t.id !== id));
    if (activeTabId === id) setActiveTabId("browser");
  }

  if (!authChecked) {
    return <div className="auth-screen">กำลังโหลด...</div>;
  }

  // Spec 18: No API key input; sign in exclusively via Google OIDC cookie session.
  if (!me) {
    return (
      <div className="auth-screen">
        <div className="auth-card">
          <h1 style={{ margin: "0 0 8px", fontSize: 26 }}>
            Möbius<span style={{ color: "var(--accent)" }}>.ide</span>
          </h1>
          <p style={{ color: "var(--muted)", margin: "0 0 24px", lineHeight: 1.5 }}>
            General AI Agent IDE — วางแผน ค้นเว็บ ใช้เบราว์เซอร์ แตก agent ย่อย และส่งมอบไฟล์สด
          </p>
          <a href="/auth/login">
            <button type="button" className="primary" style={{ width: "100%", padding: "10px 14px" }}>
              เข้าสู่ระบบด้วย Google
            </button>
          </a>
        </div>
      </div>
    );
  }

  const sidebarNode =
    activityTab === "tasks" ? (
      <TaskList
        tasks={tasks}
        selectedId={selectedTask?.id ?? null}
        onSelect={(t) => {
          setSelectedTask(t);
          setTakeover(t.takeover);
        }}
        onCreate={handleCreateTask}
      />
    ) : activityTab === "explorer" ? (
      <Explorer
        taskId={selectedTask?.id ?? null}
        artifacts={artifacts}
        onOpenFile={openCodeFile}
        onOpenArtifact={openArtifact}
      />
    ) : activityTab === "memories" ? (
      <MemoriesTab />
    ) : (
      <BillingView onBalanceChange={setCredits} />
    );

  const editorNode = (
    <EditorTabs
      taskId={selectedTask?.id ?? null}
      taskStatus={state.status}
      takeover={takeover}
      screenUrl={state.screenUrl}
      tabs={tabs}
      activeTabId={activeTabId}
      saveSignal={saveSignal}
      onSelectTab={setActiveTabId}
      onCloseTab={closeTab}
      onTakeoverChange={setTakeover}
    />
  );

  const panelNode = (
    <div className="pane">
      <div className="tabs">
        <button type="button" className={`tab ${bottomTab === "plan" ? "active" : ""}`} onClick={() => setBottomTab("plan")}>
          Plan
        </button>
        <button type="button" className={`tab ${bottomTab === "terminal" ? "active" : ""}`} onClick={() => setBottomTab("terminal")}>
          Terminal
        </button>
        <button type="button" className={`tab ${bottomTab === "agents" ? "active" : ""}`} onClick={() => setBottomTab("agents")}>
          Agents
        </button>
      </div>
      <div className="pane-body">
        {bottomTab === "plan" ? (
          <Plan steps={state.plan} />
        ) : bottomTab === "terminal" ? (
          <Terminal lines={state.terminalLines} />
        ) : (
          <Agents taskId={selectedTask?.id ?? null} />
        )}
      </div>
    </div>
  );

  const chatNode = (
    <AgentChat
      taskId={selectedTask?.id ?? null}
      messages={state.messages}
      pendingApprovals={state.pendingApprovals}
      onSend={async (text) => {
        if (selectedTask) await api.postMessage(selectedTask.id, text);
      }}
      onUpload={async (file) => {
        if (!selectedTask) return;
        const res = await api.uploadFile(selectedTask.id, file);
        await api.postMessage(selectedTask.id, `อัปโหลดไฟล์แล้วที่ ${res.path}`);
      }}
      onDecideApproval={async (callId, approved, reason) => {
        if (selectedTask) await api.decideApproval(selectedTask.id, callId, approved, reason);
      }}
    />
  );

  return (
    <div className="ide-shell">
      <header className="topbar">
        <div className="topbar-left">
          <div className="brand">
            Möbius<span>.ide</span>
          </div>
          <span className="task-title">{selectedTask ? selectedTask.goal : "No task selected"}</span>
          {selectedTask && <span className={`badge ${state.status}`}>{state.status}</span>}
        </div>
        <div className="topbar-right">
          {selectedTask && (
            <>
              {state.status === "PAUSED" ? (
                <button type="button" onClick={() => void api.resumeTask(selectedTask.id)}>
                  Resume
                </button>
              ) : (
                <button
                  type="button"
                  disabled={state.status === "WAITING_CHILDREN" || state.status === "DONE" || state.status === "CANCELLED"}
                  onClick={() => void api.pauseTask(selectedTask.id)}
                >
                  Pause
                </button>
              )}
              <button
                type="button"
                className="danger"
                disabled={state.status === "CANCELLED"}
                onClick={() => void api.cancelTask(selectedTask.id)}
              >
                Stop
              </button>
            </>
          )}
          <span style={{ color: "var(--muted)", fontSize: 12 }}>{me.email}</span>
          <button
            type="button"
            onClick={() => {
              void api.logout().then(() => setMe(null));
            }}
          >
            ออก
          </button>
        </div>
      </header>

      <div className="ide-main desktop-layout">
        <ActivityBar active={activityTab} onSelect={setActivityTab} />
        <PanelGroup direction="horizontal">
          <Panel defaultSize={18} minSize={12} collapsible>
            {sidebarNode}
          </Panel>
          <PanelResizeHandle className="resize-handle-v" />
          <Panel defaultSize={52} minSize={25}>
            <PanelGroup direction="vertical">
              <Panel defaultSize={68} minSize={25}>
                {editorNode}
              </Panel>
              <PanelResizeHandle className="resize-handle-h" />
              <Panel defaultSize={32} minSize={15} collapsible>
                {panelNode}
              </Panel>
            </PanelGroup>
          </Panel>
          <PanelResizeHandle className="resize-handle-v" />
          <Panel defaultSize={30} minSize={20} collapsible>
            {chatNode}
          </Panel>
        </PanelGroup>
      </div>

      <div className="mobile-layout">
        <div style={{ flex: 1, minHeight: 0, overflow: "hidden" }}>
          {mobilePane === "sidebar"
            ? sidebarNode
            : mobilePane === "editor"
              ? editorNode
              : mobilePane === "panel"
                ? panelNode
                : chatNode}
        </div>
        <nav className="mobile-tabs">
          <button type="button" className={mobilePane === "sidebar" ? "active" : ""} onClick={() => setMobilePane("sidebar")}>
            Tasks
          </button>
          <button type="button" className={mobilePane === "editor" ? "active" : ""} onClick={() => setMobilePane("editor")}>
            Editor
          </button>
          <button type="button" className={mobilePane === "panel" ? "active" : ""} onClick={() => setMobilePane("panel")}>
            Panel
          </button>
          <button type="button" className={mobilePane === "chat" ? "active" : ""} onClick={() => setMobilePane("chat")}>
            Chat
          </button>
        </nav>
      </div>

      <StatusBar tokens={state.tokens} seconds={state.seconds} credits={credits} connection={connection} />

      {quickOpen && (
        <div className="modal-backdrop" onClick={() => setQuickOpen(false)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <div style={{ marginBottom: 8, fontWeight: 600 }}>เปิดไฟล์ใน /workspace (Ctrl+P)</div>
            <input
              autoFocus
              placeholder="เช่น report.md หรือ src/main.py"
              value={quickQuery}
              onChange={(e) => setQuickQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && quickQuery.trim()) {
                  openCodeFile(quickQuery.trim());
                  setQuickQuery("");
                  setQuickOpen(false);
                } else if (e.key === "Escape") {
                  setQuickOpen(false);
                }
              }}
              style={{ width: "100%" }}
            />
          </div>
        </div>
      )}
    </div>
  );
}
