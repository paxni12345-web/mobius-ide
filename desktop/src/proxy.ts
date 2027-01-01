import fs from "node:fs";
import http from "node:http";
import https from "node:https";
import type { AddressInfo } from "node:net";
import path from "node:path";

const PROXY_PREFIXES = ["/v1/", "/v1", "/auth/", "/webhooks/", "/healthz"];

const MIME_TYPES: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".ico": "image/x-icon",
  ".woff2": "font/woff2",
  ".wasm": "application/wasm",
  ".map": "application/json",
};

export function normalizeUpstreamUrl(raw: string): string {
  const parsed = new URL(raw.trim());
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error("Server URL must use http:// or https://");
  }
  const cleanPath = parsed.pathname.replace(/\/+$/, "");
  return `${parsed.origin}${cleanPath}`;
}

function shouldProxy(pathname: string): boolean {
  return PROXY_PREFIXES.some((prefix) =>
    prefix.endsWith("/") ? pathname.startsWith(prefix) : pathname === prefix
  );
}

function rewriteSetCookie(cookie: string): string {
  // Strip Domain and Secure so cookies from upstream attach cleanly to http://127.0.0.1:<port>.
  return cookie
    .split(";")
    .map((part) => part.trim())
    .filter((part) => {
      const lower = part.toLowerCase();
      return !lower.startsWith("domain=") && lower !== "secure";
    })
    .join("; ");
}

export class LoopbackProxyServer {
  private readonly webDistDir: string;
  private serverUrl: string;
  private server: http.Server | null = null;
  private port = 0;

  constructor(webDistDir: string, initialServerUrl: string) {
    this.webDistDir = path.resolve(webDistDir);
    this.serverUrl = normalizeUpstreamUrl(initialServerUrl);
  }

  getServerUrl(): string {
    return this.serverUrl;
  }

  setServerUrl(nextUrl: string): string {
    this.serverUrl = normalizeUpstreamUrl(nextUrl);
    return this.serverUrl;
  }

  getPort(): number {
    return this.port;
  }

  getOrigin(): string {
    return `http://127.0.0.1:${this.port}`;
  }

  async start(): Promise<string> {
    if (this.server) return this.getOrigin();
    this.server = http.createServer((req, res) => {
      this.handleRequest(req, res);
    });
    await new Promise<void>((resolve, reject) => {
      this.server!.once("error", reject);
      this.server!.listen(0, "127.0.0.1", () => {
        const addr = this.server!.address() as AddressInfo;
        this.port = addr.port;
        resolve();
      });
    });
    return this.getOrigin();
  }

  async close(): Promise<void> {
    if (!this.server) return;
    const srv = this.server;
    this.server = null;
    await new Promise<void>((resolve, reject) => {
      srv.close((err) => (err ? reject(err) : resolve()));
    });
  }

  private handleRequest(req: http.IncomingMessage, res: http.ServerResponse): void {
    const rawUrl = req.url ?? "/";
    const rawPathPart = rawUrl.split("?")[0] ?? "/";
    let rawDecodedPath: string;
    try {
      rawDecodedPath = decodeURIComponent(rawPathPart);
    } catch {
      res.writeHead(400, { "Content-Type": "text/plain" });
      res.end("Bad path");
      return;
    }
    if (rawDecodedPath.split("/").includes("..")) {
      res.writeHead(403, { "Content-Type": "text/plain" });
      res.end("Forbidden");
      return;
    }

    let reqUrl: URL;
    try {
      reqUrl = new URL(rawUrl, this.getOrigin());
    } catch {
      res.writeHead(400, { "Content-Type": "text/plain" });
      res.end("Bad request");
      return;
    }

    if (shouldProxy(reqUrl.pathname)) {
      this.proxyRequest(req, res, reqUrl);
      return;
    }
    this.serveStatic(reqUrl.pathname, res);
  }

  private proxyRequest(
    req: http.IncomingMessage,
    res: http.ServerResponse,
    reqUrl: URL
  ): void {
    const upstream = new URL(this.serverUrl);
    const transport = upstream.protocol === "https:" ? https : http;
    const targetPath = `${upstream.pathname.replace(/\/+$/, "")}${reqUrl.pathname}${reqUrl.search}`;

    const headers: http.OutgoingHttpHeaders = { ...req.headers };
    headers.host = upstream.host;
    // Rewrite Origin to match upstream public_url so backend CSRF check succeeds.
    if (req.method && !["GET", "HEAD", "OPTIONS"].includes(req.method.toUpperCase())) {
      headers.origin = upstream.origin;
    } else if (headers.origin) {
      headers.origin = upstream.origin;
    }
    delete headers["accept-encoding"];

    const proxyReq = transport.request(
      {
        protocol: upstream.protocol,
        hostname: upstream.hostname,
        port: upstream.port || (upstream.protocol === "https:" ? 443 : 80),
        method: req.method,
        path: targetPath,
        headers,
      },
      (proxyRes) => {
        const outHeaders: http.OutgoingHttpHeaders = { ...proxyRes.headers };
        if (outHeaders["set-cookie"]) {
          const cookies = Array.isArray(outHeaders["set-cookie"])
            ? outHeaders["set-cookie"]
            : [outHeaders["set-cookie"]];
          outHeaders["set-cookie"] = cookies.map(rewriteSetCookie);
        }
        res.writeHead(proxyRes.statusCode ?? 502, outHeaders);
        // Stream directly without buffering so SSE events arrive immediately.
        proxyRes.pipe(res);
      }
    );

    proxyReq.on("error", (err) => {
      if (!res.headersSent) {
        res.writeHead(502, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            detail: `Unable to reach Möbius server (${this.serverUrl}): ${err.message}`,
          })
        );
      } else {
        res.end();
      }
    });

    req.pipe(proxyReq);
  }

  private serveStatic(pathname: string, res: http.ServerResponse): void {
    let decoded: string;
    try {
      decoded = decodeURIComponent(pathname);
    } catch {
      res.writeHead(400);
      res.end("Bad path");
      return;
    }

    const relPath = decoded === "/" ? "index.html" : decoded.replace(/^\/+/, "");
    const resolved = path.resolve(this.webDistDir, relPath);
    if (resolved !== this.webDistDir && !resolved.startsWith(this.webDistDir + path.sep)) {
      res.writeHead(403, { "Content-Type": "text/plain" });
      res.end("Forbidden");
      return;
    }

    if (fs.existsSync(resolved) && fs.statSync(resolved).isFile()) {
      const ext = path.extname(resolved).toLowerCase();
      res.writeHead(200, {
        "Content-Type": MIME_TYPES[ext] ?? "application/octet-stream",
      });
      fs.createReadStream(resolved).pipe(res);
      return;
    }

    // SPA fallback for client routes; return 404 for missing dotted asset files.
    if (path.extname(relPath)) {
      res.writeHead(404, { "Content-Type": "text/plain" });
      res.end("Not found");
      return;
    }

    const indexPath = path.join(this.webDistDir, "index.html");
    if (fs.existsSync(indexPath)) {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      fs.createReadStream(indexPath).pipe(res);
      return;
    }
    res.writeHead(404, { "Content-Type": "text/plain" });
    res.end("web/dist/index.html not found");
  }
}
