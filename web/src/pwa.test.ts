import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { shouldCacheRequest } from "./pwa.ts";

const webRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

test("manifest.webmanifest defines Möbius standalone PWA with 192 and 512 PNG icons", () => {
  const manifestPath = path.join(webRoot, "manifest.webmanifest");
  const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf-8")) as {
    name: string;
    display: string;
    icons: Array<{ src: string; sizes: string; type: string }>;
  };

  assert.equal(manifest.name, "Möbius");
  assert.equal(manifest.display, "standalone");
  const sizes = new Set(manifest.icons.map((i) => i.sizes));
  assert.ok(sizes.has("192x192"));
  assert.ok(sizes.has("512x512"));

  for (const icon of manifest.icons) {
    assert.equal(icon.type, "image/png");
    const iconFile = path.join(webRoot, "public", icon.src.replace(/^\//, ""));
    assert.ok(fs.existsSync(iconFile), `Missing icon file: ${iconFile}`);
    const header = fs.readFileSync(iconFile).subarray(0, 8);
    assert.deepEqual(
      [...header],
      [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]
    );
  }
});

test("service worker cache policy caches only static shell and never caches /v1 or /auth", () => {
  assert.equal(shouldCacheRequest("/"), true);
  assert.equal(shouldCacheRequest("/index.html"), true);
  assert.equal(shouldCacheRequest("/manifest.webmanifest"), true);
  assert.equal(shouldCacheRequest("/assets/index-abc.js"), true);
  assert.equal(shouldCacheRequest("/icons/icon-192.png"), true);

  assert.equal(shouldCacheRequest("/v1"), false);
  assert.equal(shouldCacheRequest("/v1/tasks"), false);
  assert.equal(shouldCacheRequest("/v1/tasks/123/events"), false);
  assert.equal(shouldCacheRequest("/auth"), false);
  assert.equal(shouldCacheRequest("/auth/login"), false);
  assert.equal(shouldCacheRequest("/auth/callback"), false);
  assert.equal(shouldCacheRequest("/webhooks/stripe"), false);
  assert.equal(shouldCacheRequest("/healthz"), false);
  assert.equal(shouldCacheRequest("/assets/index-abc.js", "POST"), false);
});
