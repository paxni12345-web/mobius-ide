// Shared platform detection & server URL configuration for Web, Electron Desktop, and Android (Capacitor).

export type AppPlatform = "web" | "electron" | "android";

export interface MobiusDesktopBridge {
  platform: "electron";
  getConfig: () => Promise<{ serverUrl: string; proxyPort: number }>;
  setServerUrl: (url: string) => Promise<{ serverUrl: string }>;
  checkHealth: (url?: string) => Promise<{ ok: boolean; status?: number; error?: string }>;
  onOpenServerSettings?: (callback: () => void) => () => void;
}

declare global {
  interface Window {
    mobiusDesktop?: MobiusDesktopBridge;
    Capacitor?: {
      isNativePlatform?: () => boolean;
      getPlatform?: () => string;
    };
  }
}

const SERVER_URL_STORAGE_KEY = "mobius_server_url";

export function normalizeServerUrl(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error("URL ไม่ถูกต้อง (ต้องขึ้นต้นด้วย http:// หรือ https://)");
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error("รองรับเฉพาะ http:// หรือ https://");
  }
  const cleanPath = parsed.pathname.replace(/\/+$/, "");
  return `${parsed.origin}${cleanPath}`;
}

export function detectPlatform(): AppPlatform {
  if (typeof window === "undefined") return "web";
  if (window.mobiusDesktop?.platform === "electron") return "electron";
  if (
    typeof window.Capacitor?.getPlatform === "function" &&
    window.Capacitor.getPlatform() === "android"
  ) {
    return "android";
  }
  return "web";
}

export function getServerUrl(): string {
  if (typeof window === "undefined") return "";
  if (detectPlatform() !== "android") return "";
  const raw = window.localStorage?.getItem(SERVER_URL_STORAGE_KEY) ?? "";
  if (!raw) return "";
  try {
    return normalizeServerUrl(raw);
  } catch {
    return "";
  }
}

export function setServerUrl(raw: string): string {
  const normalized = raw.trim() ? normalizeServerUrl(raw) : "";
  if (typeof window !== "undefined" && window.localStorage) {
    if (normalized) {
      window.localStorage.setItem(SERVER_URL_STORAGE_KEY, normalized);
    } else {
      window.localStorage.removeItem(SERVER_URL_STORAGE_KEY);
    }
  }
  return normalized;
}

export function apiUrl(path: string): string {
  if (!path.startsWith("/")) return path;
  if (detectPlatform() !== "android") return path;
  const base = getServerUrl();
  return base ? `${base}${path}` : path;
}
