"""Browser daemon listening on a Unix domain socket inside the browser container (spec 12, 17).

Enforces layer-2 network policy:
- Blocks service workers and WebSockets.
- Blocks non-GET/HEAD/OPTIONS requests unless allow_write=True (approved action / takeover)
  or the target domain is in trusted_domains.
- Never returns password field values in snapshots.
- Never logs takeover input text/keys.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SOCKET_PATH = os.environ.get("MOBIUS_BROWSER_SOCK", "/tmp/mobius-browser.sock")  # noqa: S108
EGRESS_PROXY = os.environ.get("MOBIUS_EGRESS_PROXY", "http://127.0.0.1:3128")
MAX_TEXT_CHARS = 15000
MAX_ELEMENTS = 200
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def is_write_allowed(
    method: str,
    url: str,
    *,
    allow_write: bool,
    trusted_domains: set[str],
) -> bool:
    """Layer-2 request gate for Playwright context.route."""
    if method.upper() in SAFE_METHODS:
        return True
    if allow_write:
        return True
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in trusted_domains)


class BrowserDaemon:
    """Maintains a single Playwright Chromium context and processes Unix socket JSON commands."""

    def __init__(self) -> None:
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._allow_write: bool = False
        self._trusted_domains: set[str] = set()
        self._blocked: list[str] = []
        self._snapshot_seq: int = 0
        self._refs: dict[str, dict[str, Any]] = {}

    async def start(self) -> None:
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(
            headless=True,
            proxy={"server": EGRESS_PROXY} if EGRESS_PROXY else None,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        self._context = await self._browser.new_context(
            viewport={"width": 1280, "height": 800},
            service_workers="block",
        )
        await self._context.route("**/*", self._route_handler)
        self._page = await self._context.new_page()

    async def _route_handler(self, route: Any) -> None:
        req = route.request
        url = str(req.url)
        method = str(req.method)
        resource_type = str(req.resource_type)
        scheme = urlparse(url).scheme.lower()

        if scheme in ("ws", "wss") or resource_type == "websocket":
            self._blocked.append(f"WS {url}")
            await route.abort("blockedbyclient")
            return

        if not is_write_allowed(
            method,
            url,
            allow_write=self._allow_write,
            trusted_domains=self._trusted_domains,
        ):
            self._blocked.append(f"{method} {url}")
            await route.abort("blockedbyclient")
            return

        await route.continue_()

    async def _snapshot(self) -> dict[str, Any]:
        assert self._page is not None
        self._snapshot_seq += 1
        snap_id = self._snapshot_seq
        raw_js = """
        () => {
          const text = (document.body ? document.body.innerText : '').slice(0, 15000);
          const selectors = [
            'a[href]', 'button', 'input', 'textarea', 'select',
            '[role="button"]', '[role="link"]', '[role="checkbox"]', '[role="textbox"]',
          ].join(',');
          const nodes = Array.from(document.querySelectorAll(selectors));
          const elements = [];
          for (const el of nodes) {
            if (elements.length >= 200) break;
            const rect = el.getBoundingClientRect();
            const style = window.getComputedStyle(el);
            const hidden = style.visibility === 'hidden' || style.display === 'none';
            if (rect.width <= 0 || rect.height <= 0 || hidden) {
              continue;
            }
            const tag = el.tagName.toLowerCase();
            const explicitRole = (el.getAttribute('role') || '').toLowerCase();
            let role = explicitRole;
            if (!role) {
              if (tag === 'a') role = 'link';
              else if (tag === 'button') role = 'button';
              else if (tag === 'select') role = 'combobox';
              else if (tag === 'textarea') role = 'textbox';
              else if (tag === 'input') {
                const itype = (el.getAttribute('type') || 'text').toLowerCase();
                if (itype === 'checkbox') role = 'checkbox';
                else if (itype === 'submit' || itype === 'button') role = 'button';
                else if (itype === 'radio') role = 'radio';
                else role = 'textbox';
              }
            }
            const inputType = tag === 'input'
              ? (el.getAttribute('type') || 'text').toLowerCase()
              : '';
            const isPassword = inputType === 'password';
            const name = (
              el.getAttribute('aria-label') ||
              el.innerText ||
              el.getAttribute('placeholder') ||
              el.getAttribute('name') ||
              el.getAttribute('title') ||
              ''
            ).trim().slice(0, 200);
            const rawVal = el.value !== undefined ? String(el.value).slice(0, 200) : '';
            const value = isPassword ? '' : rawVal;
            const href = tag === 'a' ? (el.getAttribute('href') || '') : '';
            const marker = 'mobius-ref-' + Math.random().toString(36).slice(2, 10);
            el.setAttribute('data-mobius-ref', marker);
            elements.push({ marker, role, name, value, href, inputType });
          }
          return {
            url: window.location.href,
            title: document.title || '',
            text,
            viewport: { width: window.innerWidth, height: window.innerHeight },
            elements,
          };
        }
        """
        data = await self._page.evaluate(raw_js)
        self._refs = {}
        out_elements: list[dict[str, Any]] = []
        for idx, item in enumerate(data.get("elements", [])[:MAX_ELEMENTS], start=1):
            ref = f"s{snap_id}_e{idx}"
            meta = {
                "ref": ref,
                "role": str(item.get("role", "")),
                "name": str(item.get("name", "")),
                "value": "" if item.get("inputType") == "password" else str(item.get("value", "")),
                "href": str(item.get("href", "")),
                "inputType": str(item.get("inputType", "")),
            }
            self._refs[ref] = {**meta, "marker": str(item.get("marker", ""))}
            out_elements.append(meta)

        blocked = list(self._blocked)
        self._blocked.clear()
        return {
            "url": str(data.get("url", "")),
            "title": str(data.get("title", "")),
            "text": str(data.get("text", ""))[:MAX_TEXT_CHARS],
            "viewport": data.get("viewport", {"width": 1280, "height": 800}),
            "elements": out_elements,
            "blocked": blocked,
        }

    def _require_ref(self, ref: str) -> dict[str, Any]:
        entry = self._refs.get(ref)
        if entry is None:
            raise ValueError(f"Stale or unknown ref '{ref}'. Call browser_snapshot first.")
        return entry

    async def handle(self, req: dict[str, Any]) -> dict[str, Any]:
        action = str(req.get("action", ""))
        raw_args = req.get("args")
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        allow_write = bool(req.get("allow_write", False))
        trusted = req.get("trusted_domains") or []
        self._trusted_domains = {str(d).lower().lstrip(".") for d in trusted if str(d).strip()}

        assert self._page is not None
        prev_allow = self._allow_write
        self._allow_write = allow_write
        try:
            if action == "open":
                url = str(args.get("url", ""))
                if urlparse(url).scheme.lower() not in {"http", "https"}:
                    return {"error": "Only http/https URLs are allowed"}
                await self._page.goto(url, wait_until="domcontentloaded", timeout=30000)
                return await self._snapshot()
            if action == "snapshot":
                return await self._snapshot()
            if action == "click":
                entry = self._require_ref(str(args.get("ref", "")))
                locator = self._page.locator(f'[data-mobius-ref="{entry["marker"]}"]').first
                await locator.click(timeout=10000)
                await self._page.wait_for_timeout(300)
                return await self._snapshot()
            if action == "type":
                entry = self._require_ref(str(args.get("ref", "")))
                if entry.get("inputType") == "password":
                    return {
                        "error": "Agent may not fill password fields; use ask_user and takeover."
                    }
                locator = self._page.locator(f'[data-mobius-ref="{entry["marker"]}"]').first
                await locator.fill(str(args.get("text", "")), timeout=10000)
                if bool(args.get("submit", False)):
                    await locator.press("Enter")
                    await self._page.wait_for_timeout(300)
                return await self._snapshot()
            if action == "scroll":
                direction = str(args.get("direction", "down")).lower()
                delta = 650 if direction == "down" else -650
                await self._page.mouse.wheel(0, delta)
                await self._page.wait_for_timeout(200)
                return await self._snapshot()
            if action == "back":
                await self._page.go_back(wait_until="domcontentloaded", timeout=15000)
                return await self._snapshot()
            if action == "screenshot":
                raw: bytes = await self._page.screenshot(type="jpeg", quality=75)
                return {
                    "jpeg_b64": base64.b64encode(raw).decode("ascii"),
                    "url": str(self._page.url),
                }
            if action == "input":
                # Takeover input: write allowed, NEVER log or echo typed text/keys.
                self._allow_write = True
                kind = str(args.get("type", ""))
                if kind == "click":
                    x = float(args.get("x", 0))
                    y = float(args.get("y", 0))
                    await self._page.mouse.click(x, y)
                elif kind == "text":
                    await self._page.keyboard.type(str(args.get("text", "")))
                elif kind == "key":
                    await self._page.keyboard.press(str(args.get("key", "")))
                else:
                    return {"error": f"Unknown input type: {kind}"}
                await self._page.wait_for_timeout(150)
                return {"ok": True}
            return {"error": f"Unknown browser action: {action}"}
        except Exception as exc:
            return {"error": str(exc)}
        finally:
            self._allow_write = prev_allow


async def _serve() -> None:
    sock_file = Path(SOCKET_PATH)
    await asyncio.to_thread(sock_file.unlink, True)
    daemon = BrowserDaemon()
    await daemon.start()

    async def client_connected(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw = await reader.read()
            req = json.loads(raw.decode("utf-8"))
            resp = await daemon.handle(req)
        except Exception as exc:
            resp = {"error": str(exc)}
        writer.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(client_connected, path=SOCKET_PATH)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(_serve())
