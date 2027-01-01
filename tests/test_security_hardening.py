"""Comprehensive security hardening tests covering items 1–6."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
import stripe
from fastapi.testclient import TestClient

from mobius.api.app import create_app
from mobius.api.auth import SESSION_COOKIE
from mobius.config import validate_settings
from mobius.errors import ConfigError, Forbidden, SandboxError, ToolInputError
from mobius.sandbox.docker import ExecResult, Sandbox
from mobius.sandbox.manager import (
    ExecResponse,
    RuntimeController,
    build_run_argv,
    create_manager_app,
)
from mobius.store import artifacts as artifacts_store
from mobius.store import billing as billing_store
from mobius.store import db
from mobius.store import tasks as tasks_store
from mobius.store import users as users_store
from mobius.tools.base import ToolContext
from mobius.tools.fs import FsListArgs, FsListTool, FsSearchArgs, FsSearchTool
from mobius.types import TaskStatus
from tests.conftest import (
    ADMIN_DB_URL,
    API_DB_URL,
    WEBHOOK_DB_URL,
    WORKER_DB_URL,
    FakeBrowser,
    FakeSandbox,
    create_user_with_session,
    make_settings,
)

SECURITY_DEFINER_FUNCS: tuple[str, ...] = (
    "auth_lookup_session(text)",
    "auth_upsert_google_user(uuid, text, text)",
    "auth_delete_session(text)",
    "webhook_apply_credit(uuid, bigint, text, text)",
    "account_anonymize_user(uuid, text)",
)


async def _connect_role(role: str, password: str) -> asyncpg.Connection:
    url = ADMIN_DB_URL.replace(
        "postgresql://postgres:postgres@",
        f"postgresql://{role}:{password}@",
    )
    if url == ADMIN_DB_URL:
        from urllib.parse import urlparse, urlunparse

        p = urlparse(ADMIN_DB_URL)
        netloc = f"{role}:{password}@{p.hostname}:{p.port or 5432}"
        url = urlunparse(p._replace(netloc=netloc))
    return await db.create_connection(url)


async def test_item1_security_definer_public_revoked_and_least_privilege_roles(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    webhook_pool = await db.create_pool(WEBHOOK_DB_URL, min_size=1, max_size=5)
    unpriv_role = f"mobius_unpriv_{uuid4().hex[:8]}"
    unpriv_pw = "unpriv_test_pw_123"
    unpriv_conn: asyncpg.Connection | None = None
    try:
        async with admin_pool.acquire() as conn:
            # 1) Verify NONE of the 5 SECURITY DEFINER functions grant EXECUTE to PUBLIC.
            for sig in SECURITY_DEFINER_FUNCS:
                pub_exec = await conn.fetchval(
                    "SELECT has_function_privilege('public', $1::regprocedure, 'EXECUTE')",
                    sig,
                )
                assert pub_exec is False, f"PUBLIC must NOT execute {sig}"

            # 2) Verify a fresh unprivileged role is denied on ALL 5 functions.
            await conn.execute(
                f"CREATE ROLE {unpriv_role} LOGIN PASSWORD '{unpriv_pw}' "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
            )
            await conn.execute(f"GRANT USAGE ON SCHEMA public TO {unpriv_role}")

        unpriv_conn = await _connect_role(unpriv_role, unpriv_pw)
        for sig in SECURITY_DEFINER_FUNCS:
            allowed = await unpriv_conn.fetchval(
                "SELECT has_function_privilege(current_user, $1::regprocedure, 'EXECUTE')",
                sig,
            )
            assert allowed is False, f"Unprivileged role must NOT execute {sig}"
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await unpriv_conn.fetchval("SELECT * FROM auth_lookup_session($1)", "a" * 64)

        # 3) mobius_api: denied webhook_apply_credit and denied SELECT/UPDATE/DELETE on sessions.
        async with api_pool.acquire() as conn:
            assert (
                await conn.fetchval(
                    "SELECT has_function_privilege(current_user, "
                    "'webhook_apply_credit(uuid, bigint, text, text)'::regprocedure, 'EXECUTE')"
                )
                is False
            )
            assert (
                await conn.fetchval(
                    "SELECT has_table_privilege(current_user, 'sessions', 'SELECT')"
                )
                is False
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.fetchval(
                    "SELECT webhook_apply_credit($1, 100, 'stripe_topup', 'ref_api_denied')",
                    uuid4(),
                )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.fetch("SELECT token_hash FROM sessions")

        # 4) mobius_worker: denied ALL 5 auth/webhook/account SECURITY DEFINER functions.
        async with worker_pool.acquire() as conn:
            for sig in SECURITY_DEFINER_FUNCS:
                allowed = await conn.fetchval(
                    "SELECT has_function_privilege(current_user, $1::regprocedure, 'EXECUTE')",
                    sig,
                )
                assert allowed is False, f"mobius_worker must NOT execute {sig}"
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.fetchval(
                    "SELECT webhook_apply_credit($1, 100, 'stripe_topup', 'ref_worker_denied')",
                    uuid4(),
                )

        # 5) mobius_webhook: allowed ONLY webhook_apply_credit; denied others and direct tables.
        user, _ = await create_user_with_session(
            api_pool, admin_pool, "wh-u", "wh@test.local", credits=100
        )
        task = await tasks_store.create(admin_pool, user.id, "active task to cancel on shortfall")
        async with webhook_pool.acquire() as conn:
            for sig in SECURITY_DEFINER_FUNCS:
                expected = sig == "webhook_apply_credit(uuid, bigint, text, text)"
                allowed = await conn.fetchval(
                    "SELECT has_function_privilege(current_user, $1::regprocedure, 'EXECUTE')",
                    sig,
                )
                assert allowed is expected, f"mobius_webhook EXECUTE {sig}: got {allowed}"
            for tbl in ("users", "tasks", "balances", "sessions", "ledger"):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.fetch(f"SELECT 1 FROM {tbl} LIMIT 1")  # noqa: S608

        # Refund shortfall via webhook_pool atomically suspends user AND cancels non-terminal task.
        applied = await billing_store.apply_stripe_credit(webhook_pool, user.id, 50, "cs_wh_only")
        assert applied is True
        assert await billing_store.get_balance(admin_pool, user.id) == 150
        shortfall = await billing_store.apply_stripe_refund_or_dispute(
            webhook_pool, user.id, 500, "evt_wh_shortfall"
        )
        assert shortfall is True
        assert await billing_store.get_balance(admin_pool, user.id) == 0
        assert (await tasks_store.get(admin_pool, task.id)).status == TaskStatus.CANCELLED
        async with admin_pool.acquire() as conn:
            disabled = await conn.fetchval("SELECT disabled FROM users WHERE id = $1", user.id)
        assert disabled is True

        # 6) POST /webhooks/stripe returns 503 when webhook_pool is absent (never falls back).
        settings = make_settings(tmp_path)
        app = create_app(settings, run_migrations=False)
        with TestClient(app) as client:
            app.state.webhook_pool = None
            wh_secret = settings.stripe_webhook_secret.get_secret_value()
            payload = json.dumps(
                {
                    "id": "evt_no_wh_pool",
                    "type": "checkout.session.completed",
                    "data": {
                        "object": {
                            "id": "cs_no_wh_pool",
                            "payment_status": "paid",
                            "metadata": {"user_id": str(user.id), "pack": "price_starter"},
                        }
                    },
                }
            ).encode("utf-8")
            ts = int(time.time())
            sig = stripe.WebhookSignature._compute_signature(
                f"{ts}.{payload.decode('utf-8')}", wh_secret
            )
            resp = client.post(
                "/webhooks/stripe",
                content=payload,
                headers={
                    "stripe-signature": f"t={ts},v1={sig}",
                    "content-type": "application/json",
                },
            )
            assert resp.status_code == 503
    finally:
        if unpriv_conn is not None:
            await unpriv_conn.close()
        await webhook_pool.close()
        async with admin_pool.acquire() as conn:
            await conn.execute(f"DROP OWNED BY {unpriv_role}")
            await conn.execute(f"DROP ROLE IF EXISTS {unpriv_role}")


async def test_item2_account_anonymize_rejects_forged_app_user_id_and_requires_live_session(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, api_pool, _ = pg_pools
    victim, victim_tok = await create_user_with_session(
        api_pool, admin_pool, "vic-sub", "victim@test.local", credits=500
    )
    attacker, attacker_tok = await create_user_with_session(
        api_pool, admin_pool, "atk-sub", "attacker@test.local", credits=100
    )
    await billing_store.apply_stripe_credit(admin_pool, victim.id, 100, "cs_vic_keep_ledger")

    # 1) Legacy 1-argument overload must no longer exist.
    async with admin_pool.acquire() as conn:
        old_fn = await conn.fetchval(
            "SELECT to_regprocedure('account_anonymize_user(uuid)')"
        )
        assert old_fn is None

    # 2) Forged app.user_id with bogus, empty, or attacker session hash MUST raise 'forbidden'.
    for bad_hash in ("", "short", "0" * 64, users_store.hash_session_token(attacker_tok)):
        async with db.user_tx(api_pool, victim.id) as conn:
            with pytest.raises(asyncpg.RaiseError, match="forbidden"):
                await conn.execute("SELECT account_anonymize_user($1, $2)", victim.id, bad_hash)

    # 3) Expired session for victim MUST be rejected.
    expired_tok = await users_store.create_session(api_pool, victim.id)
    expired_hash = users_store.hash_session_token(expired_tok)
    async with admin_pool.acquire() as conn:
        await conn.execute(
            "UPDATE sessions SET expires_at = now() - interval '1 minute' WHERE token_hash = $1",
            expired_hash,
        )
    async with db.user_tx(api_pool, victim.id) as conn:
        with pytest.raises(asyncpg.RaiseError, match="forbidden"):
            await conn.execute("SELECT account_anonymize_user($1, $2)", victim.id, expired_hash)

    # Victim remains completely intact.
    async with admin_pool.acquire() as conn:
        deleted_at = await conn.fetchval("SELECT deleted_at FROM users WHERE id = $1", victim.id)
        assert deleted_at is None

    # 4) users_store.delete_account rejects mismatched/empty token hash BEFORE destroying resources.
    destroy_called = False

    async def _destroy(_tid: UUID) -> None:
        nonlocal destroy_called
        destroy_called = True

    with pytest.raises(Forbidden):
        await users_store.delete_account(
            api_pool,
            tmp_path,
            victim.id,
            session_token_hash=users_store.hash_session_token(attacker_tok),
            destroy_task_resources=_destroy,
        )
    assert destroy_called is False

    # 5) Valid live session hash succeeds and preserves ledger.
    victim_hash = users_store.hash_session_token(victim_tok)
    await users_store.delete_account(
        api_pool,
        tmp_path,
        victim.id,
        session_token_hash=victim_hash,
    )
    async with admin_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT deleted_at, disabled FROM users WHERE id = $1", victim.id)
        assert row is not None and row["deleted_at"] is not None and row["disabled"] is True
        kept = await conn.fetchval("SELECT count(*) FROM ledger WHERE user_id = $1", victim.id)
        assert int(kept) == 1
    assert await users_store.get_session_user(api_pool, victim_tok) is None


async def test_item3_production_refuses_missing_api_url_or_rls_bypass_role(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, _, _ = pg_pools
    # 1) validate_settings fails closed without api_database_url / webhook_database_url.
    with pytest.raises(ConfigError, match="MOBIUS_API_DATABASE_URL"):
        validate_settings(
            make_settings(
                tmp_path,
                public_url="https://mobius.example.com",
                api_database_url=None,
            )
        )
    with pytest.raises(ConfigError, match="MOBIUS_WEBHOOK_DATABASE_URL"):
        validate_settings(
            make_settings(
                tmp_path,
                public_url="https://mobius.example.com",
                webhook_database_url=None,
            )
        )

    # 2) Lifespan refuses startup when api_database_url is missing.
    app_missing = create_app(
        make_settings(tmp_path, api_database_url=""),
        run_migrations=False,
    )
    with pytest.raises(ConfigError, match="MOBIUS_API_DATABASE_URL"):
        with TestClient(app_missing):
            pass

    # 3) Lifespan refuses startup when api_database_url points to superuser (postgres).
    app_super = create_app(
        make_settings(tmp_path, api_database_url=ADMIN_DB_URL),
        run_migrations=False,
    )
    with pytest.raises(ConfigError, match="SUPERUSER"):
        with TestClient(app_super):
            pass

    # 4) Lifespan refuses startup when api_database_url points to BYPASSRLS role (mobius_worker).
    app_bypass = create_app(
        make_settings(tmp_path, api_database_url=WORKER_DB_URL),
        run_migrations=False,
    )
    with pytest.raises(ConfigError, match="BYPASSRLS"):
        with TestClient(app_bypass):
            pass

    # 5) Lifespan refuses startup when webhook_database_url points to a BYPASSRLS role.
    app_wh_bypass = create_app(
        make_settings(tmp_path, webhook_database_url=WORKER_DB_URL),
        run_migrations=False,
    )
    with pytest.raises(ConfigError, match="BYPASSRLS"):
        with TestClient(app_wh_bypass):
            pass

    # 6) Lifespan refuses startup when api role is a MEMBER of a BYPASSRLS role (SET ROLE).
    esc_role = f"mobius_esc_{uuid4().hex[:8]}"
    esc_pw = "esc_test_pw_123"
    async with admin_pool.acquire() as conn:
        await conn.execute(
            f"CREATE ROLE {esc_role} LOGIN PASSWORD '{esc_pw}' "
            "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
        )
        await conn.execute(f"GRANT mobius_worker TO {esc_role}")
    try:
        esc_url = API_DB_URL.replace("mobius_api:test_api_pw@", f"{esc_role}:{esc_pw}@")
        app_esc = create_app(
            make_settings(tmp_path, api_database_url=esc_url),
            run_migrations=False,
        )
        with pytest.raises(ConfigError, match="member of privileged role"):
            with TestClient(app_esc):
                pass
    finally:
        async with admin_pool.acquire() as conn:
            await conn.execute(f"DROP ROLE IF EXISTS {esc_role}")

    # 7) Production boots cleanly with proper NOBYPASSRLS mobius_api + mobius_webhook roles.
    app_ok = create_app(make_settings(tmp_path), run_migrations=False)
    with TestClient(app_ok) as client:
        assert client.get("/healthz").status_code == 200


async def test_item4_delete_account_cleans_root_and_child_screenshots_and_volumes_via_manager(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, api_pool, _ = pg_pools
    settings = make_settings(
        tmp_path,
        sandbox_data_dir=tmp_path / "sb-state",
        workspace_quota_mode="loop",
    )
    user, tok = await create_user_with_session(api_pool, admin_pool, "del-u", "del@test.local")
    root_task = await tasks_store.create(admin_pool, user.id, "root task")
    child_task = await tasks_store.create(
        admin_pool, user.id, "child task", parent_id=root_task.id, role="researcher"
    )
    art = await artifacts_store.save(
        admin_pool, settings.data_dir, root_task.id, "report.txt", b"data"
    )
    store = artifacts_store.LocalBlobStore(settings.data_dir)
    for tid in (root_task.id, child_task.id):
        await store.put(
            artifacts_store.screen_key(tid),
            b"\xff\xd8\xffSHOT",
            content_type="image/jpeg",
        )
        legacy_dir = settings.data_dir / str(tid)
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "screen.jpg").write_bytes(b"\xff\xd8\xffLEGACY")

    # Wire Sandbox/Browser clients through real sandbox-manager ASGI app + RuntimeController.
    removed_containers: list[str] = []
    unmounted_paths: list[str] = []
    vols_dir = settings.sandbox_data_dir / "volumes"
    vols_dir.mkdir(parents=True, exist_ok=True)
    for tid in (root_task.id, child_task.id):
        (vols_dir / f"mobius-{tid}.img").write_bytes(b"img")
        (vols_dir / f"mobius-{tid}").mkdir(exist_ok=True)

    async def _mgr_runner(
        argv: list[str], *, timeout_s: int = 30, stdin_bytes: bytes | None = None
    ) -> ExecResponse:
        _ = timeout_s, stdin_bytes
        if argv[:2] == ["nerdctl", "rm"]:
            removed_containers.append(argv[-1])
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[0] == "mountpoint":
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[0] == "umount":
            unmounted_paths.append(argv[-1])
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)

    ctrl = RuntimeController(settings, runner=_mgr_runner)
    mgr_app = create_manager_app(settings, run_preflight=False, controller=ctrl)
    transport = httpx.ASGITransport(app=mgr_app)

    # 1) If sandbox destroy fails, DELETE /v1/me MUST fail BEFORE deleting DB records.
    app_fail = create_app(settings, run_migrations=False)

    def _failing_sb(tid: UUID) -> FakeSandbox:
        sb = FakeSandbox(tid)

        async def _boom(remove_volume: bool = False) -> None:
            _ = remove_volume
            raise SandboxError("manager offline")

        sb.destroy = _boom  # type: ignore[method-assign]
        return sb

    app_fail.state.sandbox_factory = _failing_sb
    app_fail.state.browser_factory = FakeBrowser
    with TestClient(app_fail) as client:
        client.cookies.set(SESSION_COOKIE, tok)
        fail_resp = client.delete("/v1/me", headers={"Origin": settings.public_url})
        assert fail_resp.status_code == 502
    # Account and tasks still exist for safe retry.
    assert await users_store.get_session_user(api_pool, tok) is not None
    assert (await tasks_store.get(admin_pool, root_task.id)).id == root_task.id

    # 2) Successful delete cleans artifacts, screenshots, containers, and .img volumes.
    app = create_app(settings, run_migrations=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://sandbox-manager:8080") as hc:
        with TestClient(app) as client:
            app.state.sandbox_http = hc
            client.cookies.set(SESSION_COOKIE, tok)
            resp = client.delete("/v1/me", headers={"Origin": settings.public_url})
            assert resp.status_code == 200 and resp.json() == {"deleted": True}

    assert not artifacts_store.open_path(settings.data_dir, art).exists()
    for tid in (root_task.id, child_task.id):
        assert await store.exists(artifacts_store.screen_key(tid)) is False
        assert not (settings.data_dir / str(tid) / "screen.jpg").exists()
        assert not (vols_dir / f"mobius-{tid}.img").exists()
        assert f"mobius-{tid}" in removed_containers
        assert f"mobius-br-{tid}" in removed_containers
        assert str(vols_dir / f"mobius-{tid}") in unmounted_paths


async def test_item5_hard_disk_quota_never_silently_falls_back(tmp_path: Path) -> None:
    # 1) Loop mode: mount failure raises SandboxError and NEVER calls nerdctl run or volume create.
    calls_loop: list[list[str]] = []

    async def _fail_mount_runner(
        argv: list[str], *, timeout_s: int = 30, stdin_bytes: bytes | None = None
    ) -> ExecResponse:
        _ = timeout_s, stdin_bytes
        calls_loop.append(argv)
        if argv[:2] == ["nerdctl", "inspect"]:
            return ExecResponse(exit_code=1, stdout="", stderr="missing", timed_out=False)
        if argv[0] == "mountpoint":
            return ExecResponse(exit_code=1, stdout="", stderr="", timed_out=False)
        if argv[0] == "truncate":
            await asyncio.to_thread(Path(argv[3]).write_bytes, b"img")
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[0] == "mkfs.ext4":
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[0] == "mount":
            return ExecResponse(
                exit_code=32, stdout="", stderr="permission denied", timed_out=False
            )
        return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)

    loop_settings = make_settings(
        tmp_path,
        sandbox_data_dir=tmp_path / "loop-fail",
        workspace_quota_mode="loop",
        workspace_quota_bytes=16 * 1024 * 1024,
    )
    ctrl_loop = RuntimeController(loop_settings, runner=_fail_mount_runner)
    tid = uuid4()
    with pytest.raises(SandboxError, match="refusing to fall back"):
        await ctrl_loop.ensure(tid, "sandbox")
    assert not any(c[:2] == ["nerdctl", "run"] for c in calls_loop)
    assert not any(c[:3] == ["nerdctl", "volume", "create"] for c in calls_loop)
    assert not (loop_settings.sandbox_data_dir / "volumes" / f"mobius-{tid}.img").exists()

    # 2) Loop mode: quota < 4 MiB fails closed immediately.
    tiny_settings = make_settings(
        tmp_path,
        sandbox_data_dir=tmp_path / "loop-tiny",
        workspace_quota_mode="loop",
        workspace_quota_bytes=1024 * 1024,
    )
    with pytest.raises(SandboxError, match="workspace_quota_bytes"):
        await RuntimeController(tiny_settings, runner=_fail_mount_runner).ensure(uuid4(), "sandbox")

    # 3) Loop mode: idle destroy unmounts but preserves .img; re-ensure remounts without reformat.
    mounted: set[str] = set()
    lifecycle_calls: list[list[str]] = []

    async def _ok_loop_runner(
        argv: list[str], *, timeout_s: int = 30, stdin_bytes: bytes | None = None
    ) -> ExecResponse:
        _ = timeout_s, stdin_bytes
        lifecycle_calls.append(argv)
        if argv[:2] == ["nerdctl", "inspect"]:
            return ExecResponse(exit_code=1, stdout="", stderr="missing", timed_out=False)
        if argv[0] == "mountpoint":
            return ExecResponse(
                exit_code=0 if argv[-1] in mounted else 1, stdout="", stderr="", timed_out=False
            )
        if argv[0] == "truncate":
            await asyncio.to_thread(Path(argv[3]).write_bytes, b"img")
        if argv[0] == "mount":
            mounted.add(argv[-1])
        if argv[0] == "umount":
            mounted.discard(argv[-1])
        return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)

    ctrl_ok = RuntimeController(
        make_settings(
            tmp_path,
            sandbox_data_dir=tmp_path / "loop-ok",
            workspace_quota_mode="loop",
            workspace_quota_bytes=16 * 1024 * 1024,
        ),
        runner=_ok_loop_runner,
    )
    tid_ok = uuid4()
    await ctrl_ok.ensure(tid_ok, "sandbox")
    img = tmp_path / "loop-ok" / "volumes" / f"mobius-{tid_ok}.img"
    mnt = tmp_path / "loop-ok" / "volumes" / f"mobius-{tid_ok}"
    assert img.exists() and str(mnt) in mounted
    await ctrl_ok.destroy(tid_ok, "sandbox", remove_volume=False)
    assert img.exists() and str(mnt) not in mounted
    mkfs_before = sum(1 for c in lifecycle_calls if c[0] == "mkfs.ext4")
    await ctrl_ok.ensure(tid_ok, "sandbox")
    mkfs_after = sum(1 for c in lifecycle_calls if c[0] == "mkfs.ext4")
    assert mkfs_after == mkfs_before and str(mnt) in mounted
    await ctrl_ok.destroy(tid_ok, "sandbox", remove_volume=True)
    assert not img.exists() and str(mnt) not in mounted

    # 4) Volume mode: --opt size failure raises SandboxError and NEVER falls back to plain create.
    calls_vol: list[list[str]] = []

    async def _fail_vol_runner(
        argv: list[str], *, timeout_s: int = 30, stdin_bytes: bytes | None = None
    ) -> ExecResponse:
        _ = timeout_s, stdin_bytes
        calls_vol.append(argv)
        if argv[:2] == ["nerdctl", "inspect"]:
            return ExecResponse(exit_code=1, stdout="", stderr="missing", timed_out=False)
        if argv[:3] == ["nerdctl", "volume", "create"]:
            return ExecResponse(
                exit_code=1, stdout="", stderr="unsupported opt size", timed_out=False
            )
        return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)

    ctrl_vol = RuntimeController(
        make_settings(
            tmp_path,
            sandbox_data_dir=tmp_path / "vol-fail",
            workspace_quota_mode="volume",
            workspace_quota_bytes=16 * 1024 * 1024,
        ),
        runner=_fail_vol_runner,
    )
    with pytest.raises(SandboxError, match="refusing to fall back"):
        await ctrl_vol.ensure(uuid4(), "sandbox")
    vol_creates = [c for c in calls_vol if c[:3] == ["nerdctl", "volume", "create"]]
    assert len(vol_creates) == 1
    assert any("size=16m" in tok for tok in vol_creates[0])
    assert not any(c[:2] == ["nerdctl", "run"] for c in calls_vol)


async def test_item6_tree_list_search_realpath_with_real_os_symlinks_and_ipv6_firewall(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, api_pool, _ = pg_pools
    settings = make_settings(tmp_path)

    # Verify build_run_argv omits Kata-breaking disable_ipv6 sysctl and nftables blocks IPv6.
    for kind in ("sandbox", "browser"):
        argv = build_run_argv(settings, uuid4(), kind)  # type: ignore[arg-type]
        assert "net.ipv6.conf.all.disable_ipv6=1" not in argv
        assert "net.ipv6.conf.default.disable_ipv6=1" not in argv
    def _read_nft() -> str:
        return (Path(__file__).resolve().parents[1] / "docker" / "nftables.conf").read_text(
            encoding="utf-8"
        )

    nft_conf = await asyncio.to_thread(_read_nft)
    assert "set private6" in nft_conf
    assert "meta nfproto ipv6 ip6 daddr @private6 drop" in nft_conf
    assert "meta nfproto ipv6 drop" in nft_conf
    assert 'iifname "br-*" meta nfproto ipv6 drop' in nft_conf

    # Create a real filesystem /workspace + outside directory with real OS symlinks.
    fake_root = tmp_path / "fsroot"
    ws = fake_root / "workspace"
    outside = fake_root / "outside"
    ws.mkdir(parents=True)
    outside.mkdir(parents=True)
    (outside / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")
    (ws / "safe.txt").write_text("hello safe", encoding="utf-8")
    sub = ws / "sub"
    sub.mkdir()
    (sub / "inner.txt").write_text("inner match", encoding="utf-8")
    os.symlink(outside, ws / "escape_dir")
    os.symlink(outside / "secret.txt", ws / "escape_file")
    os.symlink(sub, ws / "safe_dir_link")
    os.symlink(ws / "missing_target", ws / "broken_link")

    def _map_ws(arg: str) -> str:
        if arg == "/workspace":
            return str(ws)
        if arg.startswith("/workspace/"):
            return str(ws / arg[len("/workspace/"):])
        return arg

    def _rewrite_script(code: str) -> str:
        return code.replace("'/workspace'", repr(str(ws)))

    def _run_cmd(cmd: list[str], timeout_s: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )

    class _RealOSSymlinkSandbox(Sandbox):
        async def exec(
            self,
            argv: list[str],
            timeout_s: int = 120,
            stdin: bytes | None = None,
        ) -> ExecResult:
            _ = stdin
            if argv[0] == "realpath":
                mapped = _map_ws(argv[-1])
                res = await asyncio.to_thread(_run_cmd, ["realpath", "-m", "--", mapped], timeout_s)
                out = res.stdout.strip()
                if out == str(ws):
                    out = "/workspace"
                elif out.startswith(str(ws) + "/"):
                    out = "/workspace/" + out[len(str(ws)) + 1:]
                return ExecResult(
                    exit_code=res.returncode,
                    stdout=out + "\n",
                    stderr=res.stderr,
                    timed_out=False,
                )
            if argv[:2] == ["python3", "-c"]:
                script = _rewrite_script(argv[2])
                mapped_args = [_map_ws(a) for a in argv[3:]]
                res = await asyncio.to_thread(
                    _run_cmd, ["python3", "-c", script, *mapped_args], timeout_s
                )
                return ExecResult(
                    exit_code=res.returncode,
                    stdout=res.stdout,
                    stderr=res.stderr,
                    timed_out=False,
                )
            mapped_argv = [_map_ws(a) for a in argv]
            res = await asyncio.to_thread(_run_cmd, mapped_argv, timeout_s)
            return ExecResult(
                exit_code=res.returncode,
                stdout=res.stdout,
                stderr=res.stderr,
                timed_out=False,
            )

    user, tok = await create_user_with_session(api_pool, admin_pool, "sym-u", "sym@test.local")
    task = await tasks_store.create(admin_pool, user.id, "symlink escape test")
    real_sb = _RealOSSymlinkSandbox(task.id, settings.sandbox_image)

    # 1) GET /v1/tasks/{id}/tree rejects escaping paths and hides escaping/broken symlinks.
    app = create_app(settings, run_migrations=False)
    app.state.sandbox_factory = lambda _tid: real_sb
    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE, tok)
        r_esc_dir = client.get(f"/v1/tasks/{task.id}/tree", params={"path": "escape_dir"})
        assert r_esc_dir.status_code == 422
        r_esc_nested = client.get(
            f"/v1/tasks/{task.id}/tree", params={"path": "escape_dir/secret.txt"}
        )
        assert r_esc_nested.status_code == 422
        r_root = client.get(f"/v1/tasks/{task.id}/tree")
        assert r_root.status_code == 200
        names = {e["path"] for e in r_root.json()}
        assert "safe.txt" in names
        assert "sub" in names
        assert "escape_dir" not in names
        assert "escape_file" not in names
        assert "broken_link" not in names

    # 2) FsListTool and FsSearchTool reject escaping symlinks and never leak outside files.
    async with httpx.AsyncClient() as http:
        ctx = ToolContext(
            task_id=task.id,
            sandbox=real_sb,
            pool=admin_pool,
            http=http,
            settings=settings,
        )
        with pytest.raises(ToolInputError):
            await FsListTool().run(ctx, FsListArgs(path="escape_dir"))
        with pytest.raises(ToolInputError):
            await FsListTool().run(ctx, FsListArgs(path="escape_dir/sub"))
        list_ok = await FsListTool().run(ctx, FsListArgs(path="."))
        assert list_ok.is_error is False
        assert "safe.txt" in list_ok.content
        assert "escape_dir" not in list_ok.content
        assert "escape_file" not in list_ok.content

        with pytest.raises(ToolInputError):
            await FsSearchTool().run(ctx, FsSearchArgs(pattern="TOP_SECRET", path="escape_dir"))
        with pytest.raises(ToolInputError):
            await FsSearchTool().run(ctx, FsSearchArgs(pattern="TOP_SECRET", path="escape_file"))
        search_ok = await FsSearchTool().run(ctx, FsSearchArgs(pattern="inner match", path="."))
        assert search_ok.is_error is False
        assert "inner match" in search_ok.content
