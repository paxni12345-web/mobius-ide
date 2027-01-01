import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { apiUrl, detectPlatform, getServerUrl, normalizeServerUrl, setServerUrl } from "./platform.ts";

const originalWindow = (globalThis as Record<string, unknown>).window;

afterEach(() => {
  if (originalWindow === undefined) {
    delete (globalThis as Record<string, unknown>).window;
  } else {
    (globalThis as Record<string, unknown>).window = originalWindow;
  }
});

function mockLocalStorage() {
  const store = new Map<string, string>();
  return {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => {
      store.set(k, v);
    },
    removeItem: (k: string) => {
      store.delete(k);
    },
  };
}

test("normalizeServerUrl trims trailing slashes and rejects bad schemes", () => {
  assert.equal(normalizeServerUrl("https://mobius.example.com/"), "https://mobius.example.com");
  assert.equal(normalizeServerUrl("http://10.0.2.2:8000/api///"), "http://10.0.2.2:8000/api");
  assert.throws(() => normalizeServerUrl("ftp://example.com"));
  assert.throws(() => normalizeServerUrl("not-a-url"));
});

test("detectPlatform and apiUrl behave correctly on web, electron, and android", () => {
  // Web (no globals)
  delete (globalThis as Record<string, unknown>).window;
  assert.equal(detectPlatform(), "web");
  assert.equal(apiUrl("/v1/tasks"), "/v1/tasks");

  // Electron (uses relative loopback proxy paths)
  (globalThis as Record<string, unknown>).window = {
    mobiusDesktop: { platform: "electron" },
    localStorage: mockLocalStorage(),
  };
  assert.equal(detectPlatform(), "electron");
  assert.equal(apiUrl("/v1/tasks"), "/v1/tasks");

  // Android (uses persisted serverUrl)
  (globalThis as Record<string, unknown>).window = {
    Capacitor: { getPlatform: () => "android", isNativePlatform: () => true },
    localStorage: mockLocalStorage(),
  };
  assert.equal(detectPlatform(), "android");
  assert.equal(getServerUrl(), "");
  assert.equal(apiUrl("/v1/tasks"), "/v1/tasks");
  setServerUrl("http://10.0.2.2:8000/");
  assert.equal(getServerUrl(), "http://10.0.2.2:8000");
  assert.equal(apiUrl("/v1/tasks"), "http://10.0.2.2:8000/v1/tasks");
});
