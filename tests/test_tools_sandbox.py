"""Sandbox path/symlink confinement, manager auth, compose, Kata, and firewall tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from mobius.errors import ToolInputError
from mobius.sandbox.docker import ExecResult, resolve_workspace_path
from mobius.sandbox.manager import (
    ExecResponse,
    _CanaryListener,
    build_run_argv,
    create_manager_app,
    kata_preflight,
)
from mobius.tools import build_default_registry
from mobius.tools.base import ToolContext
from tests.conftest import FakeSandbox, make_settings


def test_path_traversal_rejected() -> None:
    with pytest.raises(ToolInputError):
        resolve_workspace_path("../../etc/passwd")
    with pytest.raises(ToolInputError):
        resolve_workspace_path("/etc/passwd")
    with pytest.raises(ToolInputError):
        resolve_workspace_path("/workspace/../etc/shadow")
    assert resolve_workspace_path("reports/q1.md") == "/workspace/reports/q1.md"


async def test_fs_read_traversal_and_symlink_escape_rejected(pg_pools: Any, tmp_path: Path) -> None:
    admin_pool, _, _ = pg_pools
    settings = make_settings(tmp_path)
    sandbox = FakeSandbox(uuid4())
    sandbox.symlinks["/workspace/escape"] = "/etc/passwd"
    sandbox.files["/workspace/ok.txt"] = b"line1\nline2\n"

    registry = build_default_registry()
    import httpx

    async with httpx.AsyncClient() as http:
        ctx = ToolContext(
            task_id=sandbox.task_id, sandbox=sandbox, pool=admin_pool, http=http, settings=settings
        )  # type: ignore[arg-type]
        res1 = await registry.execute("fs_read", {"path": "../../etc/passwd"}, ctx)
        assert res1.is_error is True

        res2 = await registry.execute("fs_read", {"path": "escape"}, ctx)
        assert res2.is_error is True

        res3 = await registry.execute("fs_read", {"path": "ok.txt"}, ctx)
        assert res3.is_error is False
        assert "1: line1" in res3.content


async def test_shell_exec_timeout_reports_timed_out(pg_pools: Any, tmp_path: Path) -> None:
    admin_pool, _, _ = pg_pools
    settings = make_settings(tmp_path)
    sandbox = FakeSandbox(uuid4())

    async def timeout_handler(
        _argv: list[str], _timeout_s: int, _stdin: bytes | None
    ) -> ExecResult:
        return ExecResult(exit_code=137, stdout="", stderr="", timed_out=True)

    sandbox.exec_handler = timeout_handler
    registry = build_default_registry()
    import httpx

    async with httpx.AsyncClient() as http:
        ctx = ToolContext(
            task_id=sandbox.task_id, sandbox=sandbox, pool=admin_pool, http=http, settings=settings
        )  # type: ignore[arg-type]
        res = await registry.execute("shell_exec", {"command": "sleep 999", "timeout_s": 1}, ctx)
        assert res.is_error is True
        assert "timed_out=true" in res.content


def test_sandbox_manager_requires_token_401(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    app = create_manager_app(settings, run_preflight=False)
    client = TestClient(app)
    tid = str(uuid4())
    assert client.post(f"/box/{tid}/sandbox/ensure").status_code == 401
    assert (
        client.post(
            f"/box/{tid}/sandbox/ensure",
            headers={"Authorization": "Bearer wrong-token"},
        ).status_code
        == 401
    )


def test_build_run_argv_uses_kata_and_network_flags(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    argv = build_run_argv(settings, uuid4(), "sandbox")
    assert argv[0] == "nerdctl"
    assert "--runtime" in argv and "io.containerd.kata.v2" in argv
    assert "--network" in argv and "mobius-box" in argv
    assert "--dns" in argv and "1.1.1.1" in argv and "8.8.8.8" in argv
    assert "PYTHONUSERBASE=/workspace/.local" in argv
    assert "NPM_CONFIG_PREFIX=/workspace/.npm-global" in argv
    assert "runc" not in argv


async def test_kata_preflight_fails_without_kvm_or_matching_kernel(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    missing_kvm = tmp_path / "no-kvm"
    with pytest.raises(Exception, match="missing"):
        await kata_preflight(settings, kvm_path=missing_kvm)

    fake_kvm = tmp_path / "kvm"
    fake_kvm.write_text("", encoding="utf-8")

    async def same_kernel_runner(_argv: list[str], **_kwargs: Any) -> ExecResponse:
        return ExecResponse(exit_code=0, stdout="6.18.0-host\n", stderr="", timed_out=False)

    with pytest.raises(Exception, match="matches host"):
        await kata_preflight(
            settings,
            kvm_path=fake_kvm,
            host_kernel="6.18.0-host",
            runner=same_kernel_runner,
        )

    async def good_runner(_argv: list[str], **_kwargs: Any) -> ExecResponse:
        return ExecResponse(exit_code=0, stdout="6.6.0-kata\n", stderr="", timed_out=False)

    await kata_preflight(
        settings,
        kvm_path=fake_kvm,
        host_kernel="6.18.0-host",
        runner=good_runner,
    )


def test_compose_has_no_docker_sock_on_api_or_worker() -> None:
    root = Path(__file__).resolve().parents[1]
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    sections = compose.split("\n  ")
    for section in sections:
        if section.startswith(("api:", "worker:")):
            assert "docker.sock" not in section
            assert "containerd.sock" not in section
            assert "/dev/kvm" not in section
    nft = (root / "docker/nftables.conf").read_text(encoding="utf-8")
    assert "169.254.169.254" in nft
    assert "172.30.0.0/24" in nft
    assert "25, 465, 587" in nft
    assert "limit rate over 50/second drop" in nft
    squid = (root / "docker/squid.conf").read_text(encoding="utf-8")
    assert "169.254.0.0/16" in squid
    assert "127.0.0.0/8" in squid
    assert "::1/128" in squid


async def test_canary_listener_falls_back_on_unassigned_bind_host() -> None:
    canary = _CanaryListener("192.0.2.123")
    await canary.start()
    try:
        assert canary.bind_host == "0.0.0.0"
        assert canary.port > 0
        assert canary.probe_hits == 0
    finally:
        await canary.close()
