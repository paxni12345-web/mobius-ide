# Möbius.ide

**General AI Agent IDE** on the web — built end-to-end according to specs `00`–`23` and `reference/` (Rounds A + B + C).

Users submit goals in the browser while the agent plans, searches the web, operates an isolated browser, spawns specialized sub-agents, executes code in an isolated sandbox, and delivers files (reports, slides, spreadsheets, web pages) live over SSE.

## Architecture

- **Backend & Worker (`src/mobius/`)** — Python 3.12, `asyncio`, FastAPI, `asyncpg`, Pydantic v2, `mypy --strict`, `ruff`.
  - **Core (`00`–`07`)**: immutable domain types & event catalog, append-only PostgreSQL event log (`events`), crash-safe `tool_calls` ledger, `fold()` ported verbatim from `reference/fold_ref.py`, anchored context estimation & safe compaction, Anthropic & OpenAI-compatible adapters, retry/fallback `Router`, independent verifier, concurrent worker with lease heartbeats and graceful `SIGTERM`.
  - **General Capabilities (`11`–`17`)**: Brave Search + egress-proxied `web_fetch` with DNS/redirect SSRF blocking and `<untrusted>` tag escaping, Playwright browser Unix-socket daemon with 2-layer write blocking & approval checks, DOCX/PDF/PPTX/XLSX artifact renderers with Thai font support (`Loma` / `fonts-thai-tlwg`) and XLSX formula-injection guard, multi-agent `spawn_agents` (`researcher`, `analyst`, `writer`, `coder`) with single-delivery rollup and role allowlist enforcement, persistent `pg_trgm` memory (`memory_save` always requires approval), browser takeover (no keystroke logging in DB).
  - **Multi-Tenant Public Launch (`18`–`23`)**: Google OIDC (PKCE + state + nonce, SHA-256 cookie sessions, CSRF `Origin` checks), `ENABLE + FORCE ROW LEVEL SECURITY` on all 9 tenant tables with non-owner `NOBYPASSRLS` `mobius_api` role, Stripe Checkout & idempotent webhook accounting with refund-shortfall suspension, strict lock ordering (`balances -> tasks -> reservations`) and atomic single-settle, Kata Containers (`nerdctl --runtime io.containerd.kata.v2`, zero fallback to `runc`) with `/dev/kvm` and guest-kernel preflight, `nftables` + `tc` + Squid egress proxy rules, per-user rate/concurrency limits, fair claiming, kill switch, user suspension, append-only `audit_log`, and PDPA export / `DELETE /v1/me` (retaining financial `ledger`).
- **Database (`migrations/001_init.sql` – `010_admin.sql`)** — PostgreSQL 16 with `LISTEN/NOTIFY` trigger (`005_notify.sql`), `pg_trgm` (`006_memory.sql`), `FORCE ROW LEVEL SECURITY` (`009_billing.sql`), append-only `audit_log`, `system_flags`, and narrow `SECURITY DEFINER` helpers for auth/webhooks/account deletion (`010_admin.sql`).
- **Web IDE (`web/`)** — React 18 + TypeScript + Vite + Monaco Editor + `react-resizable-panels` + `react-markdown` (`skipHtml`). Cookie-based auth (no API key input), auto-reconnecting fetch-stream SSE, pure idempotent `taskReducer`, live browser view with 1s refresh and viewport-scaled takeover input, sandboxed HTML preview (`<iframe sandbox="">`), `Ctrl+P` / `Ctrl+S`, and mobile bottom tabs.
- **Sandbox & Network (`docker/`, `Dockerfile`, `docker-compose.yml`)** — Multi-stage control-plane image (`Dockerfile`), separate unprivileged sandbox (`docker/sandbox.Dockerfile`) and browser (`docker/browser.Dockerfile`) images under Compose profile `build`. `sandbox-manager` runs on the Linux host via `systemd` (`deploy/mobius-sandbox-manager.service`) because `nerdctl` requires host mount privileges; `api` and `worker` reach it via `sandbox-manager:host-gateway` and never mount container sockets or `/dev/kvm`.

## Local Development & Verification

### Prerequisites
- Python 3.12+ (with `uv` or `pip`)
- Node.js 22+
- PostgreSQL 16 (with `pg_trgm` extension)
- Docker / containerd (for local DB / building images)

### Setup
```bash
cp .env.example .env
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev,render]"

cd web
npm install
npm run build
cd ..
```

### Verification Gates
```bash
.venv/bin/ruff check .
.venv/bin/mypy src
.venv/bin/pytest -v
(cd web && npx tsc --noEmit && npm run build && node --experimental-strip-types --test src/useTask.test.ts)
```

### Production Prerequisites (Specs 20, 21, 23)
- Dedicated Linux host(s) with `/dev/kvm`, `containerd`, `nerdctl`, and Kata Containers (`io.containerd.kata.v2`) — **no fallback to `runc`**.
- Host firewall (`docker/nftables.conf`) and bandwidth cap (`docker/tc-limit.sh`) applied on Linux (Docker Desktop on Mac/Windows cannot enforce these rules).
- Separate non-owner `mobius_api` (`NOBYPASSRLS`) and `mobius_worker` (`BYPASSRLS`) PostgreSQL roles provisioned via `mobius.store.db.setup_roles`.
- HTTPS, Google OIDC credentials, Stripe Checkout + webhook signing secret, separate `MOBIUS_ARTIFACT_ORIGIN` domain, secret manager, daily backups with restore drills, monitoring/alerts, and legal/PDPA review before external beta.

## Desktop App (`desktop/` — Electron)
Wraps the built IDE (`web/dist`) in a secure Electron window backed by an embedded loopback HTTP/SSE proxy (`127.0.0.1:<ephemeral>`).
- Rewrites `Origin` headers to match the upstream Möbius server so backend CSRF checks succeed seamlessly.
- Strips `Domain`/`Secure` on loopback `Set-Cookie` headers and streams SSE without buffering.
- Includes Server Settings (`Ctrl+,` or topbar ⚙️ **Server**), native menus, persistent window bounds, and external link handling.

```bash
cd web && npm install && npm run build
cd ../desktop && npm install && npm run build && npm test
npm start          # Launch desktop app in dev
npm run pack:linux # Build .AppImage / .deb (also pack:win, pack:mac)
```

## Android App (`android/` — Capacitor + Gradle)
Wraps the responsive IDE (`web/dist`) as a native Android app (`ide.mobius.app`, `compileSdk 36`, `minSdk 24`).
- Adds Android safe-area padding (`viewport-fit=cover`), dark `StatusBar`, hardware back button navigation (`@capacitor/app`), `adjustResize` keyboard handling, `mobius://auth/callback` deep-link intent filter, and WebView cookie persistence (`CookieManager`).
- Configure the Möbius server URL right inside the app (e.g. `http://10.0.2.2:8000` for Android Emulator or `https://mobius.example.com` for production).

For cross-origin Android clients connecting to a remote HTTPS backend, set:
```env
MOBIUS_ALLOWED_ORIGINS=["https://localhost","capacitor://localhost"]
MOBIUS_COOKIE_SECURE=true
MOBIUS_COOKIE_SAMESITE=none
```

```bash
cd web && npm install && npm run build && npx cap sync android
cd ../android && ./gradlew assembleDebug
# Output: android/app/build/outputs/apk/debug/app-debug.apk
```

## Cloud Architecture & Deployment (Spec 30)

Backend, PostgreSQL, Kata sandbox server, and S3-compatible object storage all run in the cloud; user devices act strictly as thin clients (installable **PWA**, **Electron Desktop**, or **Capacitor Android**). Closing the app does not stop running tasks — reopening from any device resumes live events via SSE from `last_seq`.

- **Cloud Settings (`src/mobius/config.py`)**: `MOBIUS_PUBLIC_URL` enforces `https://`; supports `MOBIUS_S3_ENDPOINT`, `MOBIUS_S3_BUCKET`, `MOBIUS_S3_KEY`, `MOBIUS_S3_SECRET`, `MOBIUS_S3_REGION`, and `MOBIUS_SANDBOX_TLS_CA`.
- **BlobStore (`src/mobius/store/artifacts.py`)**: `BlobStore` interface with `LocalBlobStore` and zero-dependency AWS SigV4 `S3BlobStore` (compatible with AWS S3, Cloudflare R2, MinIO, Backblaze B2) for task artifacts and browser screenshots.
- **PWA (`web/manifest.webmanifest`, `web/public/sw.js`, `web/src/pwa.ts`)**: `name: "Möbius"`, `display: "standalone"`, Möbius ring icons (`192×192`, `512×512`), static-shell-only Service Worker (never caches `/v1` or `/auth`), update refresh prompt, `>= 44px` touch targets with button equivalents for every shortcut on tablet/mobile, and automatic SSE resume from `last_seq` on foreground/online.
- **Deploy Files**:
  - [deploy/compose.app.yml](deploy/compose.app.yml) — Caddy (auto HTTPS) + internal-only `api` & `worker` (optional `selfhosted-db` profile)
  - [deploy/Caddyfile](deploy/Caddyfile) — HTTPS + unbuffered SSE (`flush_interval -1`) + `no-cache` for PWA shell/SW
  - [deploy/compose.sandbox.md](deploy/compose.sandbox.md) — Linux `/dev/kvm` sandbox server (`containerd` + `nerdctl` + Kata + `nftables` + private TLS)
  - [deploy/.env.example](deploy/.env.example) — Cloud environment template
  - [docs/runbook.md](docs/runbook.md) — Fresh install, upgrade, rollback, and daily backup/restore runbook

## Automated CI & Deploy Workflows
- [`.github/workflows/build-apps.yml`](.github/workflows/build-apps.yml): `backend-checks` (`ruff`, `mypy`), `web` (`tsc --noEmit`, `vite build`, unit tests), `desktop` matrix builds (Linux `.AppImage`/`.deb`, Windows `.exe`, macOS `.dmg`), and `android` debug APK (`app-debug.apk`).
- [`.github/workflows/deploy.yml`](.github/workflows/deploy.yml): Full test gate (`web` + `desktop` + `backend` `pytest` on PostgreSQL 16 with `MOBIUS_RUN_REAL_INFRA=1` and `skipped == 0`) → GHCR image build/push → SSH deploy to App Server with automatic rollback on failed `/healthz` (when `DEPLOY_HOST` secret is configured).
- [`.github/workflows/kvm-e2e.yml`](.github/workflows/kvm-e2e.yml): Real `/dev/kvm` + Kata Containers `3.15.0` + `nerdctl 2.0.3` + `nftables` + host `systemd` `mobius-sandbox-manager.service` + `docker compose up` E2E verification (deterministic local LLM driver).
- [`.github/workflows/kata-real-tasks.yml`](.github/workflows/kata-real-tasks.yml): Manual (`workflow_dispatch`) runner executing 3 real agent tasks inside Kata Containers using API keys from GitHub Secrets (`MOBIUS_ANTHROPIC_API_KEY` or `ANTHROPIC_API_KEY`, or `MOBIUS_OPENAI_API_KEY` or `OPENAI_API_KEY`; optional `MOBIUS_BRAVE_API_KEY` / `BRAVE_API_KEY`), uploading all deliverables + `report.md` / `token-report.json` as artifacts (`mobius-kata-real-tasks-<run_number>`) with full secret masking and scrubbing.

## Note on Test Environment
Tests run against real PostgreSQL 16 with real `mobius_api` (`NOBYPASSRLS`) and `mobius_worker` roles; only the LLM provider is faked via `ScriptedProvider` (per spec `10`), and `S3BlobStore` is tested end-to-end against a local SigV4-verifying fake S3 HTTP server. On hosts without `/dev/kvm`, Kata preflight and command construction are verified via unit tests and must also pass live preflight on the KVM production sandbox host before startup.
