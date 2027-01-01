import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import type { AddressInfo } from "node:net";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { LoopbackProxyServer, normalizeUpstreamUrl } from "./proxy.ts";

function makeMockUpstream(label: string) {
  let lastOrigin = "";
  const server = http.createServer((req, res) => {
    lastOrigin = String(req.headers.origin ?? "");
    if (req.url === "/healthz") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "ok", server: label }));
      return;
    }
    if (req.url === "/v1/tasks" && req.method === "POST") {
      res.writeHead(201, {
        "Content-Type": "application/json",
        "Set-Cookie": "mobius_session=abc123; Path=/; HttpOnly; Secure; Domain=example.com; SameSite=Lax",
      });
      res.end(JSON.stringify({ server: label, origin: lastOrigin }));
      return;
    }
    if (req.url === "/v1/tasks/t1/events") {
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
      });
      res.write(`id: 1\ndata: {"seq":1,"server":"${label}"}\n\n`);
      setTimeout(() => {
        res.write(`id: 2\ndata: {"seq":2,"server":"${label}"}\n\n`);
        res.end();
      }, 20);
      return;
    }
    res.writeHead(404);
    res.end();
  });
  return {
    server,
    start: async () => {
      await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
      const addr = server.address() as AddressInfo;
      return `http://127.0.0.1:${addr.port}`;
    },
    close: async () => {
      await new Promise<void>((resolve, reject) => server.close((e) => (e ? reject(e) : resolve())));
    },
  };
}

test("normalizeUpstreamUrl validates scheme and strips trailing slash", () => {
  assert.equal(normalizeUpstreamUrl("https://mobius.example.com/"), "https://mobius.example.com");
  assert.throws(() => normalizeUpstreamUrl("file:///etc/passwd"));
});

test("LoopbackProxyServer serves static files, blocks traversal, proxies JSON + SSE, and switches upstream", async () => {
  const tmpDist = fs.mkdtempSync(path.join(os.tmpdir(), "mobius-proxy-test-"));
  fs.writeFileSync(path.join(tmpDist, "index.html"), "<h1>Mobius</h1>", "utf-8");

  const upA = makeMockUpstream("A");
  const upB = makeMockUpstream("B");
  const urlA = await upA.start();
  const urlB = await upB.start();
  const proxy = new LoopbackProxyServer(tmpDist, urlA);
  const proxyOrigin = await proxy.start();

  try {
    // Static index
    const idx = await fetch(`${proxyOrigin}/`);
    assert.equal(idx.status, 200);
    assert.equal(await idx.text(), "<h1>Mobius</h1>");

    // Path traversal blocked (raw socket to prevent URL normalization by fetch)
    const traversalStatus = await new Promise<number>((resolve, reject) => {
      const req = http.request(
        { hostname: "127.0.0.1", port: proxy.getPort(), path: "/../../etc/passwd", method: "GET" },
        (res) => resolve(res.statusCode ?? 0)
      );
      req.on("error", reject);
      req.end();
    });
    assert.equal(traversalStatus, 403);

    // JSON POST proxies Origin rewrite and strips Domain/Secure on Set-Cookie
    const postRes = await fetch(`${proxyOrigin}/v1/tasks`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ goal: "hi" }),
    });
    assert.equal(postRes.status, 201);
    const body = (await postRes.json()) as { server: string; origin: string };
    assert.equal(body.server, "A");
    assert.equal(body.origin, urlA);
    const setCookie = postRes.headers.get("set-cookie") ?? "";
    assert.ok(setCookie.includes("mobius_session=abc123"));
    assert.ok(!setCookie.toLowerCase().includes("domain="));
    assert.ok(!setCookie.toLowerCase().includes("secure"));

    // Live SSE streaming passthrough
    const sseRes = await fetch(`${proxyOrigin}/v1/tasks/t1/events`);
    assert.equal(sseRes.status, 200);
    const sseText = await sseRes.text();
    assert.ok(sseText.includes('"seq":1'));
    assert.ok(sseText.includes('"seq":2'));

    // Dynamic upstream switch
    proxy.setServerUrl(urlB);
    const healthB = (await (await fetch(`${proxyOrigin}/healthz`)).json()) as { server: string };
    assert.equal(healthB.server, "B");
  } finally {
    await proxy.close();
    await upA.close();
    await upB.close();
    fs.rmSync(tmpDist, { recursive: true, force: true });
  }
});
