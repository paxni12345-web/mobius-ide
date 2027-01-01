// Möbius.ide Service Worker (spec 30)
// Caches ONLY the static app shell; NEVER caches /v1, /auth, /webhooks, or /healthz.

const CACHE_NAME = "mobius-shell-__MOBIUS_SW_VERSION__";
const SHELL_URLS = [
  "/",
  "/index.html",
  "/manifest.webmanifest",
  "/icons/icon-192.png",
  "/icons/icon-512.png",
];

function isBypassPath(pathname) {
  return (
    pathname === "/v1" ||
    pathname.startsWith("/v1/") ||
    pathname === "/auth" ||
    pathname.startsWith("/auth/") ||
    pathname === "/webhooks" ||
    pathname.startsWith("/webhooks/") ||
    pathname === "/healthz"
  );
}

function isStaticShellPath(pathname) {
  if (isBypassPath(pathname)) return false;
  return (
    pathname === "/" ||
    pathname === "/index.html" ||
    pathname === "/manifest.webmanifest" ||
    pathname.startsWith("/assets/") ||
    pathname.startsWith("/icons/")
  );
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_URLS))
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((k) => k.startsWith("mobius-shell-") && k !== CACHE_NAME)
            .map((k) => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("message", (event) => {
  if (event.data && event.data.type === "SKIP_WAITING") {
    self.skipWaiting();
  }
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (isBypassPath(url.pathname)) return;

  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req)
        .then((resp) => {
          if (resp.ok) {
            const copy = resp.clone();
            caches.open(CACHE_NAME).then((c) => c.put("/index.html", copy));
          }
          return resp;
        })
        .catch(() => caches.match("/index.html"))
    );
    return;
  }

  if (!isStaticShellPath(url.pathname)) return;

  event.respondWith(
    caches.match(req).then((cached) => {
      if (cached) {
        return cached;
      }
      return fetch(req).then((resp) => {
        if (resp.ok && resp.status === 200) {
          const copy = resp.clone();
          caches.open(CACHE_NAME).then((c) => c.put(req, copy));
        }
        return resp;
      });
    })
  );
});
