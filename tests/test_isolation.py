"""Tenant isolation, RLS, CSRF, rate limits, admin, and route matrix tests (specs 18, 21, 22)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from mobius.api.app import create_app
from mobius.api.auth import SESSION_COOKIE
from mobius.store import artifacts as artifacts_store
from mobius.store import billing as billing_store
from mobius.store import memory as memory_store
from mobius.store import tasks as tasks_store
from mobius.types import TaskStatus
from tests.conftest import (
    FakeBrowser,
    FakeSandbox,
    create_user_with_session,
    make_settings,
    sha256_hex,
)

# Every /v1 route registered on app.routes MUST appear in this matrix (spec 22).
EXPECTED_V1_MATRIX: set[tuple[str, str]] = {
    ("POST", "/v1/tasks"),
    ("GET", "/v1/tasks"),
    ("GET", "/v1/tasks/{task_id}"),
    ("GET", "/v1/tasks/{task_id}/events"),
    ("POST", "/v1/tasks/{task_id}/messages"),
    ("POST", "/v1/tasks/{task_id}/approvals/{call_id}"),
    ("POST", "/v1/tasks/{task_id}/pause"),
    ("POST", "/v1/tasks/{task_id}/resume"),
    ("POST", "/v1/tasks/{task_id}/cancel"),
    ("GET", "/v1/tasks/{task_id}/tree"),
    ("GET", "/v1/tasks/{task_id}/file"),
    ("PUT", "/v1/tasks/{task_id}/file"),
    ("POST", "/v1/tasks/{task_id}/files"),
    ("GET", "/v1/tasks/{task_id}/artifacts"),
    ("GET", "/v1/artifacts/{artifact_id}/download"),
    ("GET", "/v1/tasks/{task_id}/screen"),
    ("GET", "/v1/tasks/{task_id}/children"),
    ("POST", "/v1/tasks/{task_id}/takeover"),
    ("POST", "/v1/tasks/{task_id}/browser/input"),
    ("POST", "/v1/tasks/{task_id}/release"),
    ("GET", "/v1/memories"),
    ("DELETE", "/v1/memories/{memory_id}"),
    ("GET", "/v1/me"),
    ("GET", "/v1/me/export"),
    ("DELETE", "/v1/me"),
    ("GET", "/v1/billing/balance"),
    ("GET", "/v1/billing/ledger"),
    ("POST", "/v1/billing/checkout"),
    ("POST", "/v1/admin/users/{target_user_id}/suspend"),
    ("POST", "/v1/admin/kill-switch"),
    ("GET", "/v1/admin/audit"),
}

REQUIRED_RLS_TABLES = {
    "tasks",
    "events",
    "tool_calls",
    "artifacts",
    "memories",
    "sessions",
    "ledger",
    "balances",
    "reservations",
}


async def test_force_rls_enabled_on_all_9_tables(pg_pools: Any) -> None:
    admin_pool, _, _ = pg_pools
    async with admin_pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = ANY($1::text[])
            """,
            list(REQUIRED_RLS_TABLES),
        )
    found = {
        str(r["relname"]): (bool(r["relrowsecurity"]), bool(r["relforcerowsecurity"])) for r in rows
    }
    assert set(found.keys()) == REQUIRED_RLS_TABLES
    for table, (enabled, forced) in found.items():
        assert enabled and forced, f"{table} must have ENABLE + FORCE ROW LEVEL SECURITY"


async def test_all_v1_routes_covered_and_cross_user_isolation(
    pg_pools: Any, tmp_path: Path
) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    settings = make_settings(tmp_path)
    app = create_app(settings, run_migrations=False)
    app.state.sandbox_factory = FakeSandbox
    app.state.browser_factory = FakeBrowser

    # 1. Verify EVERY /v1 route on app.routes is declared in EXPECTED_V1_MATRIX (spec 22).
    discovered: set[tuple[str, str]] = set()

    def _walk(routes: list[Any]) -> None:
        for route in routes:
            if isinstance(route, APIRoute) and route.path.startswith("/v1/"):
                for method in route.methods:
                    if method not in {"HEAD", "OPTIONS"}:
                        discovered.add((method, route.path))
            sub = getattr(route, "routes", None)
            if sub:
                _walk(list(sub))
            orig = getattr(route, "original_router", None)
            if orig is not None and getattr(orig, "routes", None):
                _walk(list(orig.routes))

    _walk(list(app.routes))
    assert discovered == EXPECTED_V1_MATRIX, (
        f"Route matrix drift: {discovered ^ EXPECTED_V1_MATRIX}"
    )

    user_a, tok_a = await create_user_with_session(
        api_pool, admin_pool, "sub-a", "a@test.local", credits=5000
    )
    user_b, tok_b = await create_user_with_session(
        api_pool, admin_pool, "sub-b", "b@test.local", credits=5000
    )
    admin_u, tok_admin = await create_user_with_session(
        api_pool, admin_pool, "sub-adm", "adm@test.local", role="admin"
    )

    task_a = await tasks_store.create(admin_pool, user_a.id, "secret task of A")
    mem_a = await memory_store.save(
        admin_pool, user_a.id, "secret memory of A", source_task_id=task_a.id
    )
    art_a = await artifacts_store.save(
        admin_pool, settings.data_dir, task_a.id, "secret.txt", b"secret-data"
    )
    await billing_store.apply_stripe_credit(admin_pool, user_a.id, 100, "cs_a_only")

    origin_hdr = {"Origin": settings.public_url}

    with TestClient(app) as client:
        # 2. Unauthenticated -> 401.
        assert client.get("/v1/tasks").status_code == 401
        assert client.get("/v1/me").status_code == 401

        # 3. Missing/wrong Origin on non-GET -> 403 CSRF protection.
        client.cookies.set(SESSION_COOKIE, tok_b)
        assert client.post("/v1/tasks", json={"goal": "csrf"}).status_code == 403
        assert (
            client.post(
                "/v1/tasks", json={"goal": "csrf"}, headers={"Origin": "https://evil.example"}
            ).status_code
            == 403
        )

        # 4. User B list endpoints MUST NOT leak user A's records.
        assert client.get("/v1/tasks").json() == []
        assert client.get("/v1/memories").json() == []
        assert client.get("/v1/billing/ledger").json() == []

        # 5. User B accessing EVERY task/artifact/memory ID belonging to A -> 404!
        cross_cases: list[tuple[str, str, dict[str, Any] | None]] = [
            ("GET", f"/v1/tasks/{task_a.id}", None),
            ("GET", f"/v1/tasks/{task_a.id}/events", None),
            ("POST", f"/v1/tasks/{task_a.id}/messages", {"text": "hack"}),
            ("POST", f"/v1/tasks/{task_a.id}/approvals/c1", {"approved": True}),
            ("POST", f"/v1/tasks/{task_a.id}/pause", {}),
            ("POST", f"/v1/tasks/{task_a.id}/resume", {}),
            ("POST", f"/v1/tasks/{task_a.id}/cancel", {}),
            ("GET", f"/v1/tasks/{task_a.id}/tree", None),
            ("GET", f"/v1/tasks/{task_a.id}/file?path=a.txt", None),
            (
                "PUT",
                f"/v1/tasks/{task_a.id}/file",
                {"path": "a.txt", "content": "x", "base_sha256": sha256_hex("")},
            ),
            ("GET", f"/v1/tasks/{task_a.id}/artifacts", None),
            ("GET", f"/v1/artifacts/{art_a.id}/download", None),
            ("GET", f"/v1/tasks/{task_a.id}/screen", None),
            ("GET", f"/v1/tasks/{task_a.id}/children", None),
            ("POST", f"/v1/tasks/{task_a.id}/takeover", {}),
            ("POST", f"/v1/tasks/{task_a.id}/browser/input", {"type": "key", "key": "Enter"}),
            ("POST", f"/v1/tasks/{task_a.id}/release", {}),
            ("DELETE", f"/v1/memories/{mem_a.id}", None),
        ]
        for method, path, body in cross_cases:
            resp = client.request(method, path, json=body, headers=origin_hdr)
            assert resp.status_code == 404, (
                f"Expected 404 for B calling {method} {path}, got {resp.status_code}"
            )

        # Multipart upload isolation check.
        up_resp = client.post(
            f"/v1/tasks/{task_a.id}/files",
            files={"file": ("evil.txt", b"x", "text/plain")},
            headers=origin_hdr,
        )
        assert up_resp.status_code == 404

        # Non-admin calling admin endpoints -> 403.
        assert client.get("/v1/admin/audit").status_code == 403
        assert (
            client.post(
                "/v1/admin/kill-switch", json={"enabled": True}, headers=origin_hdr
            ).status_code
            == 403
        )
        assert (
            client.post(f"/v1/admin/users/{user_a.id}/suspend", headers=origin_hdr).status_code
            == 403
        )

        # User A artifact download includes attachment + nosniff + sandbox CSP.
        client.cookies.set(SESSION_COOKIE, tok_a)
        dl = client.get(f"/v1/artifacts/{art_a.id}/download")
        assert dl.status_code == 200
        assert "attachment" in dl.headers["content-disposition"]
        assert dl.headers["x-content-type-options"] == "nosniff"
        assert dl.headers["content-security-policy"] == "sandbox; default-src 'none'"

        # Thai filename encodes safely via RFC 5987 filename*=UTF-8''.
        art_thai = await artifacts_store.save(
            admin_pool, settings.data_dir, task_a.id, "รายงาน.txt", b"thai"
        )
        dl_thai = client.get(f"/v1/artifacts/{art_thai.id}/download")
        assert dl_thai.status_code == 200
        assert "filename*=UTF-8''" in dl_thai.headers["content-disposition"]
        assert dl_thai.headers["content-security-policy"] == "sandbox; default-src 'none'"

        # User A export and DELETE /v1/me (retains ledger, deletes data + artifact file).
        exp = client.get("/v1/me/export")
        assert exp.status_code == 200
        assert len(exp.json()["tasks"]) == 1
        art_path = artifacts_store.open_path(settings.data_dir, art_a)
        assert art_path.is_file()
        del_resp = client.delete("/v1/me", headers=origin_hdr)
        assert del_resp.status_code == 200
        assert not art_path.exists()
        assert client.get("/v1/me").status_code == 401

        async with admin_pool.acquire() as conn:
            kept_ledger = await conn.fetchval(
                "SELECT count(*) FROM ledger WHERE user_id = $1",
                user_a.id,
            )
        assert int(kept_ledger) == 1

        # Admin kill switch stops claiming; suspend disables user B.
        client.cookies.set(SESSION_COOKIE, tok_admin)
        ks = client.post("/v1/admin/kill-switch", json={"enabled": True}, headers=origin_hdr)
        assert ks.status_code == 200
        tb = await tasks_store.create(admin_pool, user_b.id, "blocked by kill switch")
        assert await tasks_store.claim(worker_pool, "w1", 60) is None
        client.post("/v1/admin/kill-switch", json={"enabled": False}, headers=origin_hdr)
        susp = client.post(f"/v1/admin/users/{user_b.id}/suspend", headers=origin_hdr)
        assert susp.status_code == 200
        assert (await tasks_store.get(admin_pool, tb.id)).status == TaskStatus.CANCELLED
        audit = client.get("/v1/admin/audit")
        assert audit.status_code == 200 and len(audit.json()) >= 1
        assert isinstance(UUID(str(admin_u.id)), UUID)


async def test_artifact_origin_redirect_and_rate_limit_429(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, api_pool, _ = pg_pools
    settings = make_settings(
        tmp_path,
        artifact_origin="https://artifacts.mobius.example",
        rate_limit_per_minute=2,
    )
    user, tok = await create_user_with_session(api_pool, admin_pool, "rl-u", "rl@test.local")
    task = await tasks_store.create(admin_pool, user.id, "origin test")
    art = await artifacts_store.save(admin_pool, settings.data_dir, task.id, "a.txt", b"hello")

    app = create_app(settings, run_migrations=False)
    origin_hdr = {"Origin": settings.public_url}
    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE, tok)
        redir = client.get(f"/v1/artifacts/{art.id}/download", follow_redirects=False)
        assert redir.status_code == 307
        assert (
            redir.headers["location"]
            == f"https://artifacts.mobius.example/v1/artifacts/{art.id}/download"
        )

        # Rate limit 2/min -> 3rd POST /v1/tasks returns 429.
        assert client.post("/v1/tasks", json={"goal": "g1"}, headers=origin_hdr).status_code == 201
        assert client.post("/v1/tasks", json={"goal": "g2"}, headers=origin_hdr).status_code == 201
        assert client.post("/v1/tasks", json={"goal": "g3"}, headers=origin_hdr).status_code == 429


async def test_allowed_origins_cors_and_csrf_protection(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, api_pool, _ = pg_pools
    settings = make_settings(
        tmp_path,
        allowed_origins=["https://localhost"],
    )
    _, tok = await create_user_with_session(api_pool, admin_pool, "cors-u", "cors@test.local")
    app = create_app(settings, run_migrations=False)
    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE, tok)
        ok = client.post(
            "/v1/tasks",
            json={"goal": "from android"},
            headers={"Origin": "https://localhost"},
        )
        assert ok.status_code == 201
        assert ok.headers.get("access-control-allow-origin") == "https://localhost"
        assert ok.headers.get("access-control-allow-credentials") == "true"

        blocked = client.post(
            "/v1/tasks",
            json={"goal": "from evil"},
            headers={"Origin": "https://evil.example"},
        )
        assert blocked.status_code == 403
