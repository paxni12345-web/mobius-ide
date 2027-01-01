// PWA helpers: cache policy mirror, Service Worker update prompt, and install prompt (spec 30).
import { detectPlatform } from "./platform.ts";

export interface BeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>;
  userChoice: Promise<{ outcome: "accepted" | "dismissed"; platform: string }>;
}

export function shouldCacheRequest(pathname: string, method = "GET"): boolean {
  if (method.toUpperCase() !== "GET") return false;
  if (
    pathname === "/v1" ||
    pathname.startsWith("/v1/") ||
    pathname === "/auth" ||
    pathname.startsWith("/auth/") ||
    pathname === "/webhooks" ||
    pathname.startsWith("/webhooks/") ||
    pathname === "/healthz"
  ) {
    return false;
  }
  return (
    pathname === "/" ||
    pathname === "/index.html" ||
    pathname === "/manifest.webmanifest" ||
    pathname.startsWith("/assets/") ||
    pathname.startsWith("/icons/")
  );
}

export function registerServiceWorker(
  onUpdate: (applyUpdate: () => void) => void
): () => void {
  if (typeof window === "undefined" || typeof navigator === "undefined") {
    return () => undefined;
  }
  if (detectPlatform() !== "web" || !("serviceWorker" in navigator)) {
    return () => undefined;
  }

  let disposed = false;
  let reloading = false;
  let regRef: ServiceWorkerRegistration | null = null;

  const notifyWaiting = (worker: ServiceWorker) => {
    if (disposed) return;
    onUpdate(() => {
      worker.postMessage({ type: "SKIP_WAITING" });
    });
  };

  const onControllerChange = () => {
    if (reloading) return;
    reloading = true;
    window.location.reload();
  };

  const onVisibilityChange = () => {
    if (document.visibilityState === "visible" && regRef) {
      void regRef.update().catch(() => undefined);
    }
  };

  navigator.serviceWorker.addEventListener("controllerchange", onControllerChange);
  document.addEventListener("visibilitychange", onVisibilityChange);

  navigator.serviceWorker
    .register("/sw.js")
    .then((reg) => {
      if (disposed) return;
      regRef = reg;
      if (reg.waiting && navigator.serviceWorker.controller) {
        notifyWaiting(reg.waiting);
      }
      reg.addEventListener("updatefound", () => {
        const installing = reg.installing;
        if (!installing) return;
        installing.addEventListener("statechange", () => {
          if (installing.state === "installed" && navigator.serviceWorker.controller) {
            notifyWaiting(installing);
          }
        });
      });
    })
    .catch(() => undefined);

  return () => {
    disposed = true;
    navigator.serviceWorker.removeEventListener("controllerchange", onControllerChange);
    document.removeEventListener("visibilitychange", onVisibilityChange);
  };
}
