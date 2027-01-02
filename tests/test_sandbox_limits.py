"""Tests for Item 3 (deploy.yml git checkout/rollback) and Item 5 (quotas/retention/CPU)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from mobius.errors import SandboxError
from mobius.sandbox.manager import (
    MAX_OUTPUT_BYTES,
    ExecRequest,
    ExecResponse,
    QuotaExceededError,
    RuntimeController,
    _parse_nerdctl_exec_exit_code,
    _run_capped_subprocess,
    build_exec_argv,
    build_run_argv,
    create_manager_app,
    parse_byte_size,
    parse_cpu_percent,
    parse_net_io,
)
from tests.conftest import make_settings


def test_parse_stats_helpers() -> None:
    assert parse_byte_size("0B") == 0
    assert parse_byte_size("1.5KiB") == 1536
    assert parse_byte_size("2MiB") == 2 * 1024 * 1024
    assert parse_byte_size("1.2GB") == 1_200_000_000
    assert parse_net_io("1.5GiB / 600MiB") == int(1.5 * 1024**3) + 600 * 1024**2
    assert parse_cpu_percent("198.4%") == pytest.approx(198.4)
    assert parse_cpu_percent("0.00%") == 0.0


def test_build_run_argv_uses_browser_egress_proxy_and_cpu_limit(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        egress_proxy="http://proxy:3128",
        browser_egress_proxy="http://172.31.0.2:3128",
        cpu_limit=2.0,
    )
    br_argv = build_run_argv(settings, uuid4(), "browser")
    assert "MOBIUS_EGRESS_PROXY=http://172.31.0.2:3128" in br_argv
    assert "--cpus" in br_argv
    assert br_argv[br_argv.index("--cpus") + 1] == "2"


def test_deploy_yml_has_no_broken_checkout_ff_only_and_rolls_back_real_git_repo() -> None:
    root = Path(__file__).resolve().parents[1]
    wf = (root / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
    assert "git checkout --ff-only" not in wf
    assert (
        'git checkout --detach "${TARGET_COMMIT}"' in wf
        or 'git checkout --detach "\\${TARGET_COMMIT}"' in wf
    )
    assert (
        'git checkout --detach "${PREV_SHA}"' in wf
        or 'git checkout --detach "\\${PREV_SHA}"' in wf
    )

    # Exercise the exact git fetch/detach/rollback sequence against a real bare origin + worktree.
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        origin = base / "origin.git"
        work = base / "work"
        deploy = base / "deploy"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True)
        subprocess.run(["git", "clone", str(origin), str(work)], check=True)
        subprocess.run(
            ["git", "-C", str(work), "config", "user.email", "ci@test.local"], check=True
        )
        subprocess.run(["git", "-C", str(work), "config", "user.name", "CI"], check=True)
        (work / "version.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "v1"], check=True)
        subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)
        v1 = subprocess.check_output(
            ["git", "-C", str(work), "rev-parse", "HEAD"], text=True
        ).strip()

        subprocess.run(["git", "clone", str(origin), str(deploy)], check=True)
        # Push v2 to origin.
        (work / "version.txt").write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "commit", "-am", "v2"], check=True)
        subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True)
        v2 = subprocess.check_output(
            ["git", "-C", str(work), "rev-parse", "HEAD"], text=True
        ).strip()

        # Simulate deploy script stepping from v1 -> v2, then rolling back on failed healthcheck.
        script = f"""
        set -euo pipefail
        cd "{deploy}"
        git diff --quiet && git diff --cached --quiet
        PREV_SHA="$(git rev-parse HEAD)"
        TARGET_TAG="{v2}"
        git fetch --prune origin
        git fetch origin "$TARGET_TAG" || true
        if git rev-parse --verify "${{TARGET_TAG}}^{{commit}}" >/dev/null 2>&1; then
          TARGET_COMMIT="$(git rev-parse "${{TARGET_TAG}}^{{commit}}")"
        else
          TARGET_COMMIT="$(git rev-parse origin/main)"
        fi
        git checkout --detach "$TARGET_COMMIT"
        test "$(cat version.txt)" = "v2"
        # Simulate failed healthcheck -> rollback code to PREV_SHA
        git checkout --detach "$PREV_SHA"
        test "$(cat version.txt)" = "v1"
        """
        subprocess.run(["bash", "-c", script], check=True)
        cur = subprocess.check_output(
            ["git", "-C", str(deploy), "rev-parse", "HEAD"], text=True
        ).strip()
        assert cur == v1

        # Verify dirty tracked tree is refused cleanly.
        (deploy / "version.txt").write_text("dirty\n", encoding="utf-8")
        res = subprocess.run(
            ["bash", "-c", f'cd "{deploy}" && git diff --quiet && git diff --cached --quiet'],
            check=False,
        )
        assert res.returncode != 0


async def test_volume_retention_workspace_quota_daily_quota_and_cpu_guard(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, _, _ = pg_pools
    mono_now = 1000.0
    wall_now = 1_800_000_000.0
    calls: list[list[str]] = []
    du_bytes = 1024
    net_io = "0B / 0B"
    cpu_perc = "10.0%"
    vol_ls_output = ""
    removed_volumes: list[str] = []
    removed_containers: list[str] = []

    mounted_paths: set[str] = set()

    async def cmd_runner(
        argv: list[str],
        *,
        timeout_s: int = 30,
        stdin_bytes: bytes | None = None,
    ) -> ExecResponse:
        _ = timeout_s, stdin_bytes
        calls.append(argv)
        if argv[0] == "mountpoint":
            return ExecResponse(
                exit_code=0 if argv[-1] in mounted_paths else 1,
                stdout="",
                stderr="",
                timed_out=False,
            )
        if argv[0] == "truncate":
            import asyncio

            size = int(argv[2])
            await asyncio.to_thread(Path(argv[3]).write_bytes, b"\x00" * min(size, 64))
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[0] == "mkfs.ext4":
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[0] == "mount":
            mounted_paths.add(argv[-1])
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[0] == "umount":
            mounted_paths.discard(argv[-1])
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[0] in ("chown", "chmod"):
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[:2] == ["nerdctl", "inspect"]:
            return ExecResponse(exit_code=1, stdout="", stderr="not found", timed_out=False)
        if argv[:3] == ["nerdctl", "volume", "create"]:
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[:3] == ["nerdctl", "volume", "ls"]:
            return ExecResponse(exit_code=0, stdout=vol_ls_output, stderr="", timed_out=False)
        if argv[:3] == ["nerdctl", "volume", "rm"]:
            removed_volumes.append(argv[-1])
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[:2] == ["nerdctl", "rm"]:
            removed_containers.append(argv[-1])
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[:2] == ["nerdctl", "run"]:
            return ExecResponse(exit_code=0, stdout="cid\n", stderr="", timed_out=False)
        if argv[:2] == ["nerdctl", "exec"] and "du" in argv:
            return ExecResponse(
                exit_code=0,
                stdout=f"{du_bytes}\t/workspace\n",
                stderr="",
                timed_out=False,
            )
        if argv[:2] == ["nerdctl", "stats"]:
            js = f'{{"NetIO":"{net_io}","CPUPerc":"{cpu_perc}"}}\n'
            return ExecResponse(exit_code=0, stdout=js, stderr="", timed_out=False)
        return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)

    settings = make_settings(
        tmp_path,
        sandbox_data_dir=tmp_path / "sb-state",
        workspace_quota_bytes=10 * 1024 * 1024,  # 10 MiB for fast test
        workspace_quota_mode="loop",
        daily_egress_bytes_cap=100 * 1024 * 1024,  # 100 MiB
        cpu_limit=2.0,
        cpu_sustained_seconds=600,
        cpu_high_threshold_percent=95.0,
        volume_retention_days=30,
    )
    ctrl = RuntimeController(
        settings,
        runner=cmd_runner,
        clock=lambda: mono_now,
        wall_clock=lambda: wall_now,
        admin_pool=admin_pool,
    )

    tid1 = uuid4()
    tid2 = uuid4()
    await ctrl.ensure(tid1, "sandbox", user_key="user-a")
    # Default loop mode creates sparse ext4 image and mounts with nodev,nosuid.
    assert any(c[:3] == ["truncate", "-s", str(10 * 1024 * 1024)] for c in calls)
    assert any(c[0] == "mkfs.ext4" for c in calls)
    assert any(c[:3] == ["mount", "-o", "loop,nodev,nosuid"] for c in calls)

    # 1) Workspace disk quota enforcement.
    du_bytes = 12 * 1024 * 1024
    with pytest.raises(QuotaExceededError, match="Workspace quota exceeded"):
        await ctrl.exec_cmd(tid1, "sandbox", ExecRequest(argv=["echo", "hi"]))
    assert any(a["action"] == "sandbox_workspace_quota_exceeded" for a in ctrl.alerts)
    du_bytes = 1024

    # 2) CPU limit: spike resets timer; sustained >= 600s kills container + alerts admin.
    cpu_perc = "195.0%"  # 97.5% of 2 CPUs
    await ctrl.sample_resources()
    mono_now += 300.0
    await ctrl.sample_resources()
    assert f"mobius-{tid1}" not in removed_containers

    cpu_perc = "20.0%"  # dip resets timer
    mono_now += 10.0
    await ctrl.sample_resources()

    cpu_perc = "198.0%"
    mono_now += 10.0
    await ctrl.sample_resources()
    mono_now += 599.0
    res_before = await ctrl.sample_resources()
    assert res_before["cpu_kills"] == 0
    mono_now += 2.0
    res_kill = await ctrl.sample_resources()
    assert res_kill["cpu_kills"] == 1
    assert f"mobius-{tid1}" in removed_containers
    assert any(a["action"] == "sandbox_cpu_limit_killed" for a in ctrl.alerts)

    # 3) Daily per-user network quota kills VMs, persists across restart, returns HTTP 429.
    cpu_perc = "5.0%"
    await ctrl.ensure(tid2, "sandbox", user_key="user-b")
    net_io = "70MiB / 40MiB"  # 110 MiB > 100 MiB cap
    res_q = await ctrl.sample_resources()
    assert res_q["quota_kills"] == 1
    assert f"mobius-{tid2}" in removed_containers
    assert any(a["action"] == "sandbox_data_quota_exceeded" for a in ctrl.alerts)

    # Persist check across a fresh RuntimeController instance.
    ctrl2 = RuntimeController(
        settings,
        runner=cmd_runner,
        clock=lambda: mono_now,
        wall_clock=lambda: wall_now,
        admin_pool=admin_pool,
    )
    assert ctrl2.get_user_daily_bytes("user-b") >= 100 * 1024 * 1024

    app = create_manager_app(settings, run_preflight=False, controller=ctrl2)
    client = TestClient(app)
    hdrs = {
        "Authorization": f"Bearer {settings.sandbox_token.get_secret_value()}",
        "X-Mobius-User-Id": "user-b",
    }
    resp_429 = client.post(f"/box/{uuid4()}/sandbox/ensure", headers=hdrs)
    assert resp_429.status_code == 429
    alerts_resp = client.get("/admin/alerts", headers=hdrs)
    assert alerts_resp.status_code == 200
    quotas_resp = client.get("/admin/quotas", headers=hdrs)
    assert quotas_resp.status_code == 200
    assert quotas_resp.json()["usage_by_user"]["user-b"] >= 100 * 1024 * 1024

    # Verify alerts were recorded in Postgres audit_log.
    async with admin_pool.acquire() as conn:
        actions = await conn.fetch("SELECT action FROM audit_log WHERE actor = 'sandbox-manager'")
    action_set = {r["action"] for r in actions}
    assert {
        "sandbox_workspace_quota_exceeded",
        "sandbox_cpu_limit_killed",
        "sandbox_data_quota_exceeded",
    }.issubset(action_set)

    # 4) 30-day volume retention prunes only stale, inactive mobius-* volumes (loop mode).
    old_vol = f"mobius-{uuid4()}"
    fresh_vol = f"mobius-{uuid4()}"
    vols_dir = settings.sandbox_data_dir / "volumes"
    vols_dir.mkdir(parents=True, exist_ok=True)
    old_img = vols_dir / f"{old_vol}.img"
    fresh_img = vols_dir / f"{fresh_vol}.img"
    old_img.write_bytes(b"old")
    fresh_img.write_bytes(b"fresh")
    ctrl2._volume_timestamps[old_vol] = wall_now - (31 * 86400)
    ctrl2._volume_timestamps[fresh_vol] = wall_now - (5 * 86400)
    pruned = await ctrl2.reap_expired_volumes()
    assert pruned == 1
    assert not old_img.exists()
    assert fresh_img.exists()

    # 5) Volume quota mode uses --opt size=10m explicitly.
    vol_settings = make_settings(
        tmp_path,
        sandbox_data_dir=tmp_path / "sb-vol-state",
        workspace_quota_bytes=10 * 1024 * 1024,
        workspace_quota_mode="volume",
    )
    vol_ctrl = RuntimeController(vol_settings, runner=cmd_runner)
    vol_tid = uuid4()
    await vol_ctrl.ensure(vol_tid, "sandbox", user_key="user-v")
    assert any(
        c[:3] == ["nerdctl", "volume", "create"] and "size=10m" in c for c in calls
    )
    vol_ls_output = f"mobius-{vol_tid}\n"
    await vol_ctrl.destroy(vol_tid, "sandbox", remove_volume=True)
    assert f"mobius-{vol_tid}" in removed_volumes


def test_build_exec_argv_omits_interactive_and_uses_kill_after() -> None:
    argv = build_exec_argv("mobius-abc", ["echo", "hi"], 15)
    assert "-i" not in argv
    assert argv == ["nerdctl", "exec", "mobius-abc", "timeout", "-k", "2", "15", "echo", "hi"]
    argv_i = build_exec_argv("mobius-abc", ["cat"], 15, interactive=True)
    assert "-i" in argv_i


async def test_ensure_retries_on_git_init_timeout_and_fails_closed(tmp_path: Path) -> None:
    run_count = 0
    rm_count = 0
    probe_outcomes = [
        ExecResponse(exit_code=-9, stdout="", stderr="", timed_out=True),
        ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False),
    ]

    async def _runner(
        argv: list[str], *, timeout_s: int = 30, stdin_bytes: bytes | None = None
    ) -> ExecResponse:
        nonlocal run_count, rm_count
        _ = timeout_s, stdin_bytes
        if argv[:2] == ["nerdctl", "inspect"]:
            return ExecResponse(exit_code=1, stdout="", stderr="missing", timed_out=False)
        if argv[:2] == ["nerdctl", "run"]:
            run_count += 1
            return ExecResponse(
                exit_code=0, stdout=f"{run_count:064x}\n", stderr="", timed_out=False
            )
        if argv[:2] == ["nerdctl", "rm"]:
            rm_count += 1
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[:2] == ["nerdctl", "exec"] and "git init" in " ".join(argv):
            return probe_outcomes.pop(0)
        return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)

    settings = make_settings(
        tmp_path,
        sandbox_data_dir=tmp_path / "sb-ensure",
        workspace_quota_mode="volume",
        workspace_quota_bytes=16 * 1024 * 1024,
    )
    ctrl = RuntimeController(settings, runner=_runner)
    tid = uuid4()
    await ctrl.ensure(tid, "sandbox")
    assert run_count == 2
    assert rm_count == 1

    # When both attempts fail the readiness probe, ensure() raises SandboxError.
    probe_outcomes.extend(
        [
            ExecResponse(exit_code=-9, stdout="", stderr="", timed_out=True),
            ExecResponse(exit_code=-9, stdout="", stderr="", timed_out=True),
        ]
    )
    with pytest.raises(SandboxError, match="Failed to initialize healthy box"):
        await ctrl.ensure(uuid4(), "sandbox")


async def test_exec_cmd_recovers_from_quota_timeout_and_stage1_vs_stage2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    cid_seq = 0
    du_outcomes = [
        ExecResponse(exit_code=-9, stdout="", stderr="", timed_out=True),
        ExecResponse(exit_code=0, stdout="1024\t/workspace\n", stderr="", timed_out=False),
    ]
    cmd_outcome = ExecResponse(exit_code=0, stdout="RECOVERED_OK\n", stderr="", timed_out=False)
    reap_outcome = ExecResponse(
        exit_code=0, stdout="MOBIUS_HEALTH_OK\n", stderr="", timed_out=False
    )

    async def _runner(
        argv: list[str], *, timeout_s: int = 30, stdin_bytes: bytes | None = None
    ) -> ExecResponse:
        nonlocal cid_seq
        _ = timeout_s, stdin_bytes
        calls.append(argv)
        if argv[:2] == ["nerdctl", "inspect"]:
            return ExecResponse(exit_code=1, stdout="", stderr="missing", timed_out=False)
        if argv[:2] == ["nerdctl", "run"]:
            cid_seq += 1
            return ExecResponse(
                exit_code=0, stdout=f"{cid_seq:064x}\n", stderr="", timed_out=False
            )
        if argv[:2] == ["nerdctl", "exec"] and "du" in argv:
            if du_outcomes:
                return du_outcomes.pop(0)
            return ExecResponse(
                exit_code=0, stdout="1024\t/workspace\n", stderr="", timed_out=False
            )
        if argv[:2] == ["nerdctl", "exec"] and "MOBIUS_HEALTH_OK" in " ".join(argv):
            return reap_outcome
        if argv[:2] == ["nerdctl", "exec"] and "git init" in " ".join(argv):
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        if argv[:2] == ["nerdctl", "exec"] and "user-cmd" in " ".join(argv):
            return cmd_outcome
        return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)

    settings = make_settings(
        tmp_path,
        sandbox_data_dir=tmp_path / "sb-rec",
        workspace_quota_mode="volume",
        workspace_quota_bytes=16 * 1024 * 1024,
    )
    ctrl = RuntimeController(settings, runner=_runner)
    tid = uuid4()
    await ctrl.ensure(tid, "sandbox")
    assert cid_seq == 1

    # 1) Quota timeout (du returns -9) triggers box restart before running user-cmd.
    res_q = await ctrl.exec_cmd(tid, "sandbox", ExecRequest(argv=["echo", "user-cmd"]))
    assert res_q.exit_code == 0 and res_q.stdout == "RECOVERED_OK\n"
    assert cid_seq == 2

    # 1b) Runtime-level container state error (paused/no running task) also restarts;
    # a normal guest "du:" error does not.
    du_outcomes.extend(
        [
            ExecResponse(
                exit_code=1,
                stdout="",
                stderr="Error: container has no running task",
                timed_out=False,
            ),
            ExecResponse(
                exit_code=1,
                stdout="",
                stderr="du: cannot access '/workspace/missing is paused': No such file",
                timed_out=False,
            ),
        ]
    )
    res_qp = await ctrl.exec_cmd(tid, "sandbox", ExecRequest(argv=["echo", "user-cmd"]))
    assert res_qp.exit_code == 0 and res_qp.stdout == "RECOVERED_OK\n"
    assert cid_seq == 3

    # 2) Inner timeout (exit_code=124) uses Stage-1 reap without restarting VM.
    cmd_outcome = ExecResponse(exit_code=124, stdout="", stderr="", timed_out=True)
    res_s1 = await ctrl.exec_cmd(tid, "sandbox", ExecRequest(argv=["echo", "user-cmd"]))
    assert res_s1.timed_out is True
    assert cid_seq == 3

    # 3) Stage-1 reap failure escalates to Stage-2 restart.
    reap_outcome = ExecResponse(exit_code=-9, stdout="", stderr="", timed_out=True)
    res_s2a = await ctrl.exec_cmd(tid, "sandbox", ExecRequest(argv=["echo", "user-cmd"]))
    assert res_s2a.timed_out is True
    assert cid_seq == 4

    # 4) Outer kill (exit_code=-9) goes directly to Stage-2 restart without Stage-1 reap.
    calls.clear()
    cmd_outcome = ExecResponse(exit_code=-9, stdout="", stderr="", timed_out=True)
    res_s2b = await ctrl.exec_cmd(tid, "sandbox", ExecRequest(argv=["echo", "user-cmd"]))
    assert res_s2b.timed_out is True
    assert cid_seq == 5
    assert not any("MOBIUS_HEALTH_OK" in " ".join(c) for c in calls)

    # 5) _force_remove_container kills wedged shim PIDs and retries nerdctl rm -f.
    killed_cids: list[str] = []
    rm_attempts = 0
    cid_hex = "ab" * 32

    def _fake_kill(cid: str) -> list[int]:
        killed_cids.append(cid)
        return [4242]

    monkeypatch.setattr("mobius.sandbox.manager._kill_container_shim_processes", _fake_kill)

    async def _rm_runner(
        argv: list[str], *, timeout_s: int = 30, stdin_bytes: bytes | None = None
    ) -> ExecResponse:
        nonlocal rm_attempts
        _ = timeout_s, stdin_bytes
        if argv[:2] == ["nerdctl", "rm"]:
            rm_attempts += 1
            if rm_attempts == 1:
                return ExecResponse(exit_code=-9, stdout="", stderr="", timed_out=True)
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)
        return ExecResponse(exit_code=0, stdout=f"{cid_hex}\n", stderr="", timed_out=False)

    ctrl_rm = RuntimeController(settings, runner=_rm_runner)
    rm_final = await ctrl_rm._force_remove_container("mobius-test", cid_hex)
    assert rm_final.exit_code == 0
    assert killed_cids == [cid_hex]
    assert rm_attempts == 2


def test_parse_nerdctl_exec_exit_code() -> None:
    assert (
        _parse_nerdctl_exec_exit_code(
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 124"\n'
        )
        == 124
    )
    assert _parse_nerdctl_exec_exit_code("FATA[0000] exec failed with exit code 137\n\n") == 137
    assert (
        _parse_nerdctl_exec_exit_code(
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 124"\n'
            'time="2027-01-02T08:27:36Z" level=fatal msg="exec failed with exit code 1"\n'
        )
        == 1
    )
    assert (
        _parse_nerdctl_exec_exit_code(
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 124"\n'
            "normal trailing output\n"
        )
        is None
    )
    assert (
        _parse_nerdctl_exec_exit_code(
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 0"\n'
        )
        is None
    )
    assert _parse_nerdctl_exec_exit_code("") is None
    assert _parse_nerdctl_exec_exit_code("some unrelated error\n") is None


async def test_run_capped_subprocess_recovers_nerdctl_exec_exit_codes() -> None:
    cases = [
        (
            1,
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 124"\n',
            124,
            True,
        ),
        (
            1,
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 137"\n',
            137,
            True,
        ),
        (
            1,
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 9"\n',
            9,
            True,
        ),
        (
            1,
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 2"\n',
            2,
            False,
        ),
        (
            1,
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 124"\n'
            'time="2027-01-02T08:27:36Z" level=fatal msg="exec failed with exit code 1"\n',
            1,
            False,
        ),
        (
            1,
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 0"\n',
            1,
            False,
        ),
        (
            0,
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 124"\n',
            0,
            False,
        ),
        (
            1,
            'time="2027-01-02T08:27:35Z" level=fatal msg="signal: killed"\n',
            1,
            True,
        ),
        (
            1,
            "guest output: signal: killed\n"
            'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 2"\n',
            2,
            False,
        ),
    ]
    script = "import sys; sys.stderr.write(sys.argv[2]); sys.exit(int(sys.argv[1]))"
    for proc_rc, stderr_payload, expected_rc, expected_timed_out in cases:
        res = await _run_capped_subprocess(
            [sys.executable, "-c", script, str(proc_rc), stderr_payload],
            timeout_s=10,
        )
        assert res.exit_code == expected_rc, (proc_rc, stderr_payload, res)
        assert res.timed_out is expected_timed_out, (proc_rc, stderr_payload, res)

    large_script = (
        "import sys; "
        f"sys.stderr.buffer.write(b'x' * ({MAX_OUTPUT_BYTES} + 4096) + "
        'b\'time="2027-01-02T08:27:35Z" level=fatal msg="exec failed with exit code 124"\\n\'); '
        "sys.exit(1)"
    )
    large_res = await _run_capped_subprocess([sys.executable, "-c", large_script], timeout_s=10)
    assert len(large_res.stderr.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert large_res.exit_code == 124
    assert large_res.timed_out is True
