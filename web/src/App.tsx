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
import {
  apiUrl,
  detectPlatform,
  getServerUrl,
  normalizeServerUrl,
  setServerUrl,
} from "./platform";
import { registerServiceWorker, type BeforeInstallPromptEvent } from "./pwa";
import { StatusBar } from "./StatusBar";
import { TaskList } from "./TaskList";
import { useTask } from "./useTask";

type BottomTab = "plan" | "terminal" | "agents";
type MobilePane = "sidebar" | "editor" | "panel" | "chat";

const DEFAULT_BROWSER_TAB: EditorTab = { id: "browser", kind: "browser", title: "Browser สด" };
const LAST_TASK_STORAGE_KEY = "mobius_last_task_id";

function readLastTaskId(): string | null {
  try {
    return window.localStorage?.getItem(LAST_TASK_STORAGE_KEY) || null;
  } catch {
    return null;
  }
}

function writeLastTaskId(id: string | null): void {
  try {
    if (id) {
      window.localStorage?.setItem(LAST_TASK_STORAGE_KEY, id);
    } else {
      window.localStorage?.removeItem(LAST_TASK_STORAGE_KEY);
    }
  } catch {
    // ignore storage quota/privacy mode errors
  }
}

export function App() {
  const platform = detectPlatform();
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

  // PWA update & install prompts (spec 30)
  const [swUpdate, setSwUpdate] = useState<(() => void) | null>(null);
  const [installPrompt, setInstallPrompt] = useState<BeforeInstallPromptEvent | null>(null);

  // Server connection settings (used by Desktop & Android apps, optional on Web)
  const [serverModal, setServerModal] = useState(false);
  const [loginServerOpen, setLoginServerOpen] = useState(platform !== "web");
  const [activeServerUrl, setActiveServerUrl] = useState(() => getServerUrl());
  const [serverInput, setServerInput] = useState(() => getServerUrl());
  const [serverStatus, setServerStatus] = useState<{ ok: boolean; text: string } | null>(null);
  const [serverBusy, setServerBusy] = useState(false);

  const { state, connection } = useTask(selectedTask?.id ?? null, selectedTask?.status ?? "QUEUED");

  function selectTask(task: Task | null) {
    setSelectedTask(task);
    setTakeover(task ? task.takeover : false);
    writeLastTaskId(task ? task.id : null);
  }

  async function loadAuthAndTasks() {
    setAuthChecked(false);
    try {
      const profile = await api.getMe();
      setMe(profile);
      setCredits(profile.credits);
      const list = await api.listTasks();
      setTasks(list);
      if (list.length > 0) {
        const lastId = readLastTaskId();
        const restored = (lastId ? list.find((t) => t.id === lastId) : undefined) ?? list[0];
        selectTask(restored);
      } else {
        selectTask(null);
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setMe(null);
      } else {
        setMe(null);
      }
    } finally {
      setAuthChecked(true);
    }
  }

  // Register Service Worker update listener & install prompt (web PWA only)
  useEffect(() => {
    const unregisterSw = registerServiceWorker((applyUpdate) => {
      setSwUpdate(() => applyUpdate);
    });
    const onBeforeInstall = (e: Event) => {
      e.preventDefault();
      setInstallPrompt(e as BeforeInstallPromptEvent);
    };
    const onInstalled = () => setInstallPrompt(null);
    window.addEventListener("beforeinstallprompt", onBeforeInstall);
    window.addEventListener("appinstalled", onInstalled);
    return () => {
      unregisterSw();
      window.removeEventListener("beforeinstallprompt", onBeforeInstall);
      window.removeEventListener("appinstalled", onInstalled);
    };
  }, []);

  // Refresh task list silently when returning to the app (multi-device sync per spec 30)
  useEffect(() => {
    if (!me) return;
    const onVisible = () => {
      if (document.visibilityState !== "visible") return;
      void api
        .listTasks()
        .then((list) => {
          setTasks(list);
          setSelectedTask((cur) => {
            if (!cur) return list[0] ?? null;
            return list.find((t) => t.id === cur.id) ?? cur;
          });
        })
        .catch(() => undefined);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [me?.id]);

  useEffect(() => {
    if (platform === "electron" && window.mobiusDesktop) {
      void window.mobiusDesktop.getConfig().then((cfg) => {
        setActiveServerUrl(cfg.serverUrl);
        setServerInput(cfg.serverUrl);
      });
      const unsub = window.mobiusDesktop.onOpenServerSettings?.(() => {
        setServerModal(true);
      });
      void loadAuthAndTasks();
      return () => unsub?.();
    }
    void loadAuthAndTasks();
    return undefined;
  }, []);

  // Native Android status bar & hardware back button integration (Capacitor)
  useEffect(() => {
    if (platform !== "android") return;
    let removeBack: (() => void) | undefined;

    void import("@capacitor/status-bar")
      .then(({ StatusBar, Style }) => {
        void StatusBar.setStyle({ style: Style.Dark });
        void StatusBar.setBackgroundColor({ color: "#161922" });
      })
      .catch(() => undefined);

    void import("@capacitor/app")
      .then(({ App: CapApp }) =>
        CapApp.addListener("backButton", () => {
          if (serverModal) {
            setServerModal(false);
          } else if (quickOpen) {
            setQuickOpen(false);
          } else if (mobilePane !== "chat") {
            setMobilePane("chat");
          } else {
            void CapApp.minimizeApp();
          }
        })
      )
      .then((handle) => {
        removeBack = () => void handle.remove();
      })
      .catch(() => undefined);

    return () => removeBack?.();
  }, [platform, serverModal, quickOpen, mobilePane]);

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
      } else if (e.key === "Escape") {
        if (quickOpen) setQuickOpen(false);
        if (serverModal) setServerModal(false);
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [quickOpen, serverModal]);

  async function saveServerConfig() {
    setServerBusy(true);
    setServerStatus(null);
    try {
      const normalized = serverInput.trim() ? normalizeServerUrl(serverInput) : "";
      if (platform === "electron" && window.mobiusDesktop) {
        if (!normalized) {
          throw new Error("กรุณาระบุ URL ของเซิร์ฟเวอร์ Möbius");
        }
        const health = await window.mobiusDesktop.checkHealth(normalized);
        if (!health.ok) {
          throw new Error(
            `เชื่อมต่อไม่ได้${health.status ? ` (HTTP ${health.status})` : health.error ? `: ${health.error}` : ""}`
          );
        }
        const res = await window.mobiusDesktop.setServerUrl(normalized);
        setActiveServerUrl(res.serverUrl);
        setServerInput(res.serverUrl);
        setServerStatus({ ok: true, text: `เชื่อมต่อสำเร็จ: ${res.serverUrl}` });
      } else {
        const health = await api.checkHealth(normalized);
        if (!health.ok) {
          throw new Error(
            `เชื่อมต่อไม่ได้${health.status ? ` (HTTP ${health.status})` : health.error ? `: ${health.error}` : ""}`
          );
        }
        const saved = setServerUrl(normalized);
        setActiveServerUrl(saved);
        setServerInput(saved);
        setServerStatus({ ok: true, text: `เชื่อมต่อสำเร็จ: ${saved || window.location.origin}` });
      }
      await loadAuthAndTasks();
    } catch (err) {
      setServerStatus({
        ok: false,
        text: err instanceof Error ? err.message : "เชื่อมต่อเซิร์ฟเวอร์ไม่สำเร็จ",
      });
    } finally {
      setServerBusy(false);
    }
  }

  async function handleInstallPwa() {
    if (!installPrompt) return;
    await installPrompt.prompt();
    await installPrompt.userChoice.catch(() => undefined);
    setInstallPrompt(null);
  }

  async function handleCreateTask(goal: string) {
    const task = await api.createTask(goal);
    setTasks((prev) => [task, ...prev]);
    selectTask(task);
    setMobilePane("chat");
  }

  function submitQuickOpen() {
    const trimmed = quickQuery.trim();
    if (!trimmed) return;
    openCodeFile(trimmed);
    setQuickQuery("");
    setQuickOpen(false);
  }

  function openCodeFile(path: string) {
    const id = `file:${path}`;
    setTabs((prev) =>
      prev.some((t) => t.id === id)
        ? prev
        : [...prev, { id, kind: "code", title: path.split("/").pop() || path, path }]
    );
    setActiveTabId(id);
    setMobilePane("editor");
  }

  function openArtifact(artifact: Artifact) {
    const id = `art:${artifact.id}`;
    setTabs((prev) =>
      prev.some((t) => t.id === id)
        ? prev
        : [...prev, { id, kind: "artifact", title: artifact.name, artifact }]
    );
    setActiveTabId(id);
    setMobilePane("editor");
  }

  function closeTab(id: string) {
    setTabs((prev) => prev.filter((t) => t.id !== id));
    if (activeTabId === id) setActiveTabId("browser");
  }

  const platformLabel =
    platform === "electron" ? "Desktop" : platform === "android" ? "Android" : "Web";

  const updateBannerNode = swUpdate ? (
    <div className="update-banner" role="status">
      <span>พบเวอร์ชันใหม่ของ Möbius</span>
      <button type="button" className="primary" onClick={() => swUpdate()}>
        รีเฟรชอัปเดต
      </button>
    </div>
  ) : null;

  const serverForm = (
    <div style={{ display: "flex", flexDirection: "column", gap: 8, textAlign: "left" }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <span style={{ fontSize: 12, color: "var(--muted)" }}>โหมดแอป</span>
        <span className="badge">{platformLabel}</span>
      </div>
      <label style={{ fontSize: 12, color: "var(--muted)" }}>
        URL เซิร์ฟเวอร์ Möbius.ide
        <input
          type="url"
          placeholder="https://mobius.example.com"
          value={serverInput}
          onChange={(e) => setServerInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") void saveServerConfig();
          }}
          style={{ width: "100%", marginTop: 4 }}
        />
      </label>
      {activeServerUrl && (
        <div style={{ fontSize: 11, color: "var(--muted)" }}>ใช้งานอยู่: {activeServerUrl}</div>
      )}
      {serverStatus && (
        <div style={{ fontSize: 12, color: serverStatus.ok ? "var(--ok)" : "var(--err)" }}>
          {serverStatus.text}
        </div>
      )}
      <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
        <button type="button" className="primary" disabled={serverBusy} onClick={() => void saveServerConfig()}>
          {serverBusy ? "กำลังทดสอบ..." : "ทดสอบและบันทึก"}
        </button>
      </div>
    </div>
  );

  if (!authChecked) {
    return (
      <div className="ide-shell">
        {updateBannerNode}
        <div className="auth-screen" style={{ flex: 1 }}>
          กำลังโหลด...
        </div>
      </div>
    );
  }

  // Spec 18: No API key input; sign in exclusively via Google OIDC cookie session.
  if (!me) {
    return (
      <div className="ide-shell">
        {updateBannerNode}
        <div className="auth-screen" style={{ flex: 1 }}>
          <div className="auth-card">
            <div style={{ marginBottom: 8 }}>
              <span className="badge">{platformLabel}</span>
            </div>
            <h1 style={{ margin: "0 0 8px", fontSize: 26 }}>
              Möbius<span style={{ color: "var(--accent)" }}>.ide</span>
            </h1>
            <p style={{ color: "var(--muted)", margin: "0 0 20px", lineHeight: 1.5 }}>
              General AI Agent IDE — วางแผน ค้นเว็บ ใช้เบราว์เซอร์ แตก agent ย่อย และส่งมอบไฟล์สด
            </p>
            <a href={apiUrl("/auth/login")}>
              <button type="button" className="primary" style={{ width: "100%", padding: "10px 14px" }}>
                เข้าสู่ระบบด้วย Google
              </button>
            </a>
            {installPrompt && (
              <div style={{ marginTop: 10 }}>
                <button type="button" style={{ width: "100%" }} onClick={() => void handleInstallPwa()}>
                  📲 ติดตั้งแอป
                </button>
              </div>
            )}
            <div style={{ marginTop: 14 }}>
              <button
                type="button"
                style={{ width: "100%" }}
                onClick={() => setLoginServerOpen((v) => !v)}
              >
                ⚙️ ตั้งค่าเซิร์ฟเวอร์ {loginServerOpen ? "▲" : "▼"}
              </button>
            </div>
            {loginServerOpen && (
              <div
                style={{
                  marginTop: 12,
                  paddingTop: 12,
                  borderTop: "1px solid var(--border)",
                }}
              >
                {serverForm}
              </div>
            )}
          </div>
        </div>
      </div>
    );
  }

  const sidebarNode =
    activityTab === "tasks" ? (
      <TaskList
        tasks={tasks}
        selectedId={selectedTask?.id ?? null}
        onSelect={selectTask}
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
      onQuickOpen={() => setQuickOpen(true)}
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
      {updateBannerNode}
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
          <button type="button" title="เปิดไฟล์ (Ctrl+P)" onClick={() => setQuickOpen(true)}>
            📂 เปิดไฟล์
          </button>
          {installPrompt && (
            <button type="button" title="ติดตั้งแอป" onClick={() => void handleInstallPwa()}>
              📲 ติดตั้งแอป
            </button>
          )}
          <button type="button" title="Server Settings" onClick={() => setServerModal(true)}>
            ⚙️ Server
          </button>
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
        <div style={{ flex: 1, minHeight: 0, overflow: "hidden", display: "flex", flexDirection: "column" }}>
          {mobilePane === "sidebar" ? (
            <>
              <div className="mobile-subtabs">
                <button type="button" className={activityTab === "tasks" ? "active" : ""} onClick={() => setActivityTab("tasks")}>
                  Tasks
                </button>
                <button type="button" className={activityTab === "explorer" ? "active" : ""} onClick={() => setActivityTab("explorer")}>
                  Files
                </button>
                <button type="button" className={activityTab === "memories" ? "active" : ""} onClick={() => setActivityTab("memories")}>
                  Memory
                </button>
                <button type="button" className={activityTab === "billing" ? "active" : ""} onClick={() => setActivityTab("billing")}>
                  Credits
                </button>
              </div>
              <div style={{ flex: 1, minHeight: 0, overflow: "hidden" }}>{sidebarNode}</div>
            </>
          ) : mobilePane === "editor" ? (
            editorNode
          ) : mobilePane === "panel" ? (
            panelNode
          ) : (
            chatNode
          )}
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
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 8 }}>
              <strong style={{ fontWeight: 600 }}>เปิดไฟล์ใน /workspace (Ctrl+P)</strong>
              <button type="button" onClick={() => setQuickOpen(false)}>
                ปิด
              </button>
            </div>
            <input
              autoFocus
              placeholder="เช่น report.md หรือ src/main.py"
              value={quickQuery}
              onChange={(e) => setQuickQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  submitQuickOpen();
                } else if (e.key === "Escape") {
                  setQuickOpen(false);
                }
              }}
              style={{ width: "100%" }}
            />
            <div style={{ display: "flex", gap: 8, justifyContent: "flex-end", marginTop: 10 }}>
              <button type="button" onClick={() => setQuickOpen(false)}>
                ปิด (Esc)
              </button>
              <button type="button" className="primary" disabled={!quickQuery.trim()} onClick={submitQuickOpen}>
                เปิดไฟล์
              </button>
            </div>
          </div>
        </div>
      )}

      {serverModal && (
        <div className="modal-backdrop" onClick={() => setServerModal(false)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 10 }}>
              <strong style={{ fontSize: 14 }}>ตั้งค่าการเชื่อมต่อเซิร์ฟเวอร์</strong>
              <button type="button" onClick={() => setServerModal(false)}>
                ✕
              </button>
            </div>
            {serverForm}
          </div>
        </div>
      )}
    </div>
  );
}
