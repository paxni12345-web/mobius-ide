import fs from "node:fs";
import path from "node:path";
import { app, BrowserWindow, ipcMain, Menu, shell } from "electron";
import { LoopbackProxyServer, normalizeUpstreamUrl } from "./proxy";

interface DesktopConfig {
  serverUrl: string;
  bounds?: { width: number; height: number };
}

const DEFAULT_SERVER_URL = process.env.MOBIUS_SERVER_URL || "https://mobius.example.com";

let proxyServer: LoopbackProxyServer | null = null;
let mainWindow: BrowserWindow | null = null;

function configPath(): string {
  return path.join(app.getPath("userData"), "config.json");
}

function loadConfig(): DesktopConfig {
  try {
    const raw = fs.readFileSync(configPath(), "utf-8");
    const parsed = JSON.parse(raw) as Partial<DesktopConfig>;
    return {
      serverUrl: parsed.serverUrl
        ? normalizeUpstreamUrl(parsed.serverUrl)
        : DEFAULT_SERVER_URL,
      bounds: parsed.bounds,
    };
  } catch {
    return { serverUrl: DEFAULT_SERVER_URL };
  }
}

function saveConfig(cfg: DesktopConfig): void {
  const file = configPath();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify(cfg, null, 2), "utf-8");
}

function resolveWebDistDir(): string {
  if (app.isPackaged) {
    return path.join(process.resourcesPath, "web-dist");
  }
  return path.resolve(__dirname, "../../web/dist");
}

function resolveIconPath(): string | undefined {
  const candidate = path.resolve(__dirname, "../assets/icon.png");
  return fs.existsSync(candidate) ? candidate : undefined;
}

function buildMenu(): Menu {
  return Menu.buildFromTemplate([
    {
      label: "Möbius IDE",
      submenu: [
        {
          label: "Server Settings...",
          accelerator: "CmdOrCtrl+,",
          click: () => mainWindow?.webContents.send("mobius:open-server-settings"),
        },
        { type: "separator" },
        { role: "quit" },
      ],
    },
    { role: "editMenu" },
    {
      label: "View",
      submenu: [
        { role: "reload" },
        { role: "forceReload" },
        { role: "toggleDevTools" },
        { type: "separator" },
        { role: "resetZoom" },
        { role: "zoomIn" },
        { role: "zoomOut" },
        { type: "separator" },
        { role: "togglefullscreen" },
      ],
    },
    { role: "windowMenu" },
  ]);
}

async function createMainWindow(): Promise<void> {
  const cfg = loadConfig();
  proxyServer = new LoopbackProxyServer(resolveWebDistDir(), cfg.serverUrl);
  const localOrigin = await proxyServer.start();

  mainWindow = new BrowserWindow({
    width: cfg.bounds?.width ?? 1440,
    height: cfg.bounds?.height ?? 900,
    minWidth: 960,
    minHeight: 640,
    title: "Möbius.ide",
    backgroundColor: "#0f1117",
    icon: resolveIconPath(),
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  Menu.setApplicationMenu(buildMenu());

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    try {
      const parsed = new URL(url);
      if (parsed.origin === localOrigin || parsed.hostname === "accounts.google.com") {
        return { action: "allow" };
      }
    } catch {
      return { action: "deny" };
    }
    void shell.openExternal(url);
    return { action: "deny" };
  });

  mainWindow.on("close", () => {
    if (!mainWindow) return;
    const [width, height] = mainWindow.getSize();
    const current = loadConfig();
    saveConfig({ ...current, bounds: { width, height } });
  });

  mainWindow.on("closed", () => {
    mainWindow = null;
  });

  await mainWindow.loadURL(localOrigin);
}

ipcMain.handle("mobius:get-config", () => ({
  serverUrl: proxyServer?.getServerUrl() ?? loadConfig().serverUrl,
  proxyPort: proxyServer?.getPort() ?? 0,
}));

ipcMain.handle("mobius:set-server-url", (_event, rawUrl: string) => {
  const normalized = normalizeUpstreamUrl(rawUrl);
  proxyServer?.setServerUrl(normalized);
  const current = loadConfig();
  saveConfig({ ...current, serverUrl: normalized });
  return { serverUrl: normalized };
});

ipcMain.handle("mobius:check-health", async (_event, rawUrl?: string) => {
  const base = rawUrl ? normalizeUpstreamUrl(rawUrl) : (proxyServer?.getServerUrl() ?? DEFAULT_SERVER_URL);
  try {
    const resp = await fetch(`${base}/healthz`, { signal: AbortSignal.timeout(5000) });
    return { ok: resp.ok, status: resp.status };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : "Network error" };
  }
});

app.whenReady().then(() => {
  void createMainWindow();
  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      void createMainWindow();
    }
  });
});

app.on("before-quit", () => {
  if (proxyServer) {
    void proxyServer.close();
    proxyServer = null;
  }
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") {
    app.quit();
  }
});
