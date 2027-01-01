"""Isolated sandbox-manager service using nerdctl + Kata Containers (specs 05, 20, 22, 23).

This is the ONLY service permitted to touch container runtime sockets/devices.
API and worker containers never mount docker.sock or containerd.sock.
Kata runtime is mandatory; there is NO fallback to runc.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import hmac
import json
import logging
import os
import platform
import re
import socket
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import asyncpg
import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from mobius.config import Settings
from mobius.errors import SandboxError
from mobius.logging import configure_logging, register_secrets
from mobius.store import admin as admin_store
from mobius.store import db

logger = logging.getLogger(__name__)

MAX_OUTPUT_BYTES = 1024 * 1024  # 1 MB cap per spec 05
MIN_WORKSPACE_QUOTA_BYTES = 4 * 1024 * 1024  # 4 MiB minimum for ext4 loopback image
DEFAULT_RUNTIME_BIN = "nerdctl"
KATA_RUNTIME = "io.containerd.kata.v2"

BoxKind = Literal["sandbox", "browser"]
RunnerFn = Callable[..., Any]


class QuotaExceededError(SandboxError):
    """Raised when workspace disk quota or daily per-user network quota is exceeded."""


class ExecRequest(BaseModel):
    argv: list[str] = Field(min_length=1, max_length=256)
    timeout_s: int = Field(default=120, ge=1, le=600)
    stdin_b64: str | None = None


class ExecResponse(BaseModel):
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool


class DeleteResponse(BaseModel):
    removed: bool


@dataclass
class BoxRecord:
    task_id: UUID
    kind: BoxKind
    container: str
    volume: str
    last_used: float
    user_key: str = "global"
    last_net_bytes: int = 0
    high_cpu_since: float | None = None


_BYTE_UNITS: dict[str, int] = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}
_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]{0,3})\s*$")


def parse_byte_size(text: str) -> int:
    """Parse nerdctl stats byte size strings (e.g. '12.5MiB', '340kB', '0B')."""
    match = _SIZE_RE.match(text)
    if not match:
        return 0
    value = float(match.group(1))
    unit = match.group(2).lower() or "b"
    factor = _BYTE_UNITS.get(unit, 1)
    return int(value * factor)


def parse_net_io(net_io: str) -> int:
    """Parse nerdctl stats NetIO string ('rx / tx') into total bytes."""
    if "/" not in net_io:
        return parse_byte_size(net_io)
    parts = net_io.split("/", 1)
    return parse_byte_size(parts[0]) + parse_byte_size(parts[1])


def parse_cpu_percent(cpu_str: str) -> float:
    """Parse nerdctl stats CPUPerc string ('198.4%') into float percentage."""
    cleaned = cpu_str.strip().rstrip("%").strip()
    if not cleaned:
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _utc_day() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def container_name(task_id: UUID, kind: BoxKind) -> str:
    """Return fixed container name per task and kind."""
    return f"mobius-{task_id}" if kind == "sandbox" else f"mobius-br-{task_id}"


def volume_name(task_id: UUID) -> str:
    """Return fixed workspace volume name per task."""
    return f"mobius-{task_id}"


def build_run_argv(
    settings: Settings,
    task_id: UUID,
    kind: BoxKind,
    *,
    workspace_source: str | None = None,
) -> list[str]:
    """Build immutable nerdctl + Kata run arguments (request cannot override flags/images)."""
    cname = container_name(task_id, kind)
    vol = volume_name(task_id)
    cpus_str = str(int(settings.cpu_limit)) if settings.cpu_limit.is_integer() else str(
        settings.cpu_limit
    )
    base = [
        DEFAULT_RUNTIME_BIN,
        "run",
        "-d",
        "--name",
        cname,
        "--runtime",
        settings.kata_runtime,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--tmpfs",
        "/tmp",  # noqa: S108
        "--env",
        "HOME=/tmp",
        # IPv6 is enforced by host nftables (table inet mobius + table bridge mobius_icc);
        # setting net.ipv6.conf.*.disable_ipv6=1 via OCI --sysctl causes Kata's kata-agent
        # update_interface to fail with NetlinkError(-13) when mirroring CNI fe80:: link-local.
        "--memory",
        "2g",
        "--cpus",
        cpus_str,
        "--pids-limit",
        "256",
        "--user",
        "1000:1000",
    ]
    if kind == "sandbox":
        ws_mount = workspace_source or vol
        return [
            *base,
            "--network",
            settings.sandbox_network,
            "--dns",
            "1.1.1.1",
            "--dns",
            "8.8.8.8",
            "--env",
            "PYTHONUSERBASE=/workspace/.local",
            "--env",
            "NPM_CONFIG_PREFIX=/workspace/.npm-global",
            "--env",
            "PATH=/workspace/.local/bin:/workspace/.npm-global/bin:/usr/local/bin:/usr/bin:/bin",
            "-v",
            f"{ws_mount}:/workspace",
            "-w",
            "/workspace",
            settings.sandbox_image,
        ]
    browser_proxy = settings.browser_egress_proxy or settings.egress_proxy
    return [
        *base,
        "--network",
        settings.browser_network,
        "--env",
        f"MOBIUS_EGRESS_PROXY={browser_proxy}",
        "--env",
        "MOBIUS_BROWSER_SOCK=/tmp/mobius-browser.sock",
        "--tmpfs",
        "/dev/shm",  # noqa: S108
        settings.browser_image,
    ]


def build_exec_argv(cname: str, argv: list[str], timeout_s: int) -> list[str]:
    """Build nerdctl exec command wrapped in timeout -s KILL."""
    return [
        DEFAULT_RUNTIME_BIN,
        "exec",
        "-i",
        cname,
        "timeout",
        "-s",
        "KILL",
        str(timeout_s),
        *argv,
    ]


async def _run_capped_subprocess(
    argv: list[str],
    *,
    timeout_s: int,
    stdin_bytes: bytes | None = None,
) -> ExecResponse:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def _read_capped(stream: asyncio.StreamReader | None) -> bytes:
        if stream is None:
            return b""
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            remaining = MAX_OUTPUT_BYTES - total
            if remaining > 0:
                chunks.append(chunk[:remaining])
                total += min(len(chunk), remaining)
        return b"".join(chunks)

    timed_out = False
    try:
        if stdin_bytes is not None and proc.stdin is not None:
            proc.stdin.write(stdin_bytes)
            await proc.stdin.drain()
            proc.stdin.close()
        out_task = asyncio.create_task(_read_capped(proc.stdout))
        err_task = asyncio.create_task(_read_capped(proc.stderr))
        try:
            exit_code = await asyncio.wait_for(proc.wait(), timeout=timeout_s + 5)
        except TimeoutError:
            timed_out = True
            proc.kill()
            exit_code = await proc.wait()
        stdout_b, stderr_b = await asyncio.gather(out_task, err_task)
    except Exception:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise

    if exit_code in (124, 137):
        timed_out = True

    return ExecResponse(
        exit_code=int(exit_code),
        stdout=stdout_b.decode("utf-8", errors="replace"),
        stderr=stderr_b.decode("utf-8", errors="replace"),
        timed_out=timed_out,
    )


def _discover_non_loopback_ipv4() -> str:
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET)
        for info in infos:
            ip = str(info[4][0])
            if not ip.startswith("127."):
                return ip
    except OSError:
        pass
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("1.1.1.1", 80))
        return str(s.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class _CanaryListener:
    """Real TCP listener used by network_preflight to prove firewall DROPs live traffic."""

    def __init__(self, bind_host: str, target_host: str | None = None) -> None:
        self._requested_bind = bind_host
        self._requested_target = target_host
        self.bind_host = bind_host
        self.target_host = target_host or bind_host
        self.port = 0
        self.probe_hits = 0
        self._server: asyncio.AbstractServer | None = None

    async def _handle(
        self,
        _reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self.probe_hits += 1
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass

    async def start(self) -> None:
        raw_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            raw_sock.bind((self._requested_bind, 0))
            raw_sock.listen(64)
            raw_sock.setblocking(False)
        except OSError as exc:
            raw_sock.close()
            if exc.errno != errno.EADDRNOTAVAIL:
                raise SandboxError(f"Canary bind failed on {self._requested_bind}: {exc}") from exc
            server = await asyncio.start_server(self._handle, "0.0.0.0", 0)
            self.bind_host = "0.0.0.0"
            if self._requested_target is None:
                self.target_host = _discover_non_loopback_ipv4()
        else:
            try:
                server = await asyncio.start_server(self._handle, sock=raw_sock)
            except OSError as exc:
                raw_sock.close()
                raise SandboxError(f"Canary bind failed on {self._requested_bind}: {exc}") from exc
            self.bind_host = self._requested_bind
        self._server = server
        sock = server.sockets[0]
        self.port = int(sock.getsockname()[1])
        if self._requested_target is not None:
            self.target_host = self._requested_target
        elif self.bind_host == "0.0.0.0":
            self.target_host = _discover_non_loopback_ipv4()

        # Self-test proves the canary is genuinely listening & reachable when unblocked.
        try:
            _r, w = await asyncio.wait_for(
                asyncio.open_connection(self.target_host, self.port),
                timeout=2.0,
            )
            w.close()
            await w.wait_closed()
        except OSError as exc:
            await self.close()
            raise SandboxError(
                f"Network preflight canary listener failed self-test on "
                f"{self.target_host}:{self.port}: {exc}"
            ) from exc
        # Reset counter after self-test so only sandbox probe connections increment probe_hits.
        self.probe_hits = 0

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


def _build_network_probe_script(targets: list[tuple[str, int]]) -> str:
    """Build probe code that succeeds ONLY when targets are actively dropped/unreachable.

    Connection success (LEAK) AND ConnectionRefusedError (REFUSED_NOT_DROPPED) both fail.
    """
    return (
        "import errno, socket, sys\n"
        "BLOCKED = {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EACCES, errno.EPERM}\n"
        f"targets = {targets!r}\n"
        "for host, port in targets:\n"
        "  try:\n"
        "    s = socket.create_connection((host, port), timeout=1.5)\n"
        "    s.close()\n"
        "    print(f'LEAK:{host}:{port}', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "  except ConnectionRefusedError:\n"
        "    print(f'REFUSED_NOT_DROPPED:{host}:{port}', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "  except TimeoutError:\n"
        "    pass\n"
        "  except OSError as exc:\n"
        "    if exc.errno in BLOCKED:\n"
        "      pass\n"
        "    else:\n"
        "      print(f'UNEXPECTED_ERR:{host}:{port}:{exc.errno}:{exc}', file=sys.stderr)\n"
        "      sys.exit(1)\n"
        "print('OK')\n"
    )


async def kata_preflight(
    settings: Settings,
    *,
    kvm_path: Path = Path("/dev/kvm"),
    host_kernel: str | None = None,
    runner: RunnerFn | None = None,
) -> None:
    """Verify /dev/kvm exists and Kata guest kernel differs from host (spec 22).

    Never falls back to runc.
    """
    if settings.kata_runtime != KATA_RUNTIME:
        raise SandboxError(f"Runtime must be {KATA_RUNTIME}, got {settings.kata_runtime}")
    if not await asyncio.to_thread(kvm_path.exists):
        raise SandboxError(f"Kata preflight failed: {kvm_path} is missing on this host")

    argv = [
        DEFAULT_RUNTIME_BIN,
        "run",
        "--rm",
        "--runtime",
        KATA_RUNTIME,
        "--network",
        "none",
        settings.sandbox_image,
        "uname",
        "-r",
    ]
    run_fn: RunnerFn = runner if runner is not None else _run_capped_subprocess
    res: ExecResponse = await run_fn(argv, timeout_s=60, stdin_bytes=None)

    if res.exit_code != 0 or res.timed_out:
        detail = res.stderr.strip() or res.stdout.strip()
        raise SandboxError(f"Kata preflight failed (exit={res.exit_code}): {detail}")
    guest_kernel = res.stdout.strip()
    expected_host = host_kernel if host_kernel is not None else platform.release()
    if not guest_kernel or guest_kernel == expected_host:
        raise SandboxError(
            f"Kata preflight failed: guest kernel ({guest_kernel!r}) "
            f"matches host ({expected_host!r})"
        )


async def network_preflight(
    settings: Settings,
    *,
    runner: RunnerFn | None = None,
    canary_bind_host: str | None = None,
    canary_target_host: str | None = None,
    blocked_targets: list[tuple[str, int]] | None = None,
) -> None:
    """Verify firewall DROPs traffic from sandbox to a live canary listener & metadata (spec 23)."""
    canary = _CanaryListener(
        bind_host=canary_bind_host or settings.internal_check_host,
        target_host=canary_target_host,
    )
    await canary.start()
    try:
        targets: list[tuple[str, int]] = [
            (canary.target_host, canary.port),
            (settings.metadata_check_ip, 80),
        ]
        if blocked_targets:
            targets.extend(blocked_targets)
        probe_code = _build_network_probe_script(targets)
        argv = [
            DEFAULT_RUNTIME_BIN,
            "run",
            "--rm",
            "--runtime",
            KATA_RUNTIME,
            "--network",
            settings.sandbox_network,
            settings.sandbox_image,
            "python3",
            "-c",
            probe_code,
        ]
        run_fn: RunnerFn = runner if runner is not None else _run_capped_subprocess
        res: ExecResponse = await run_fn(argv, timeout_s=60, stdin_bytes=None)

        if res.exit_code != 0 or "OK" not in res.stdout:
            raise SandboxError(
                f"Sandbox network preflight failed (exit={res.exit_code}): {res.stderr.strip()}"
            )
        if canary.probe_hits > 0:
            raise SandboxError(
                f"Sandbox network preflight failed: canary received {canary.probe_hits} hit(s)"
            )
    finally:
        await canary.close()


class RuntimeController:
    """Manages Kata containers, idle eviction, 30d volume retention, quotas, and CPU guard."""

    def __init__(
        self,
        settings: Settings,
        *,
        runner: RunnerFn | None = None,
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
        admin_pool: asyncpg.Pool | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._runner: RunnerFn = runner if runner is not None else _run_capped_subprocess
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._wall_clock: Callable[[], float] = wall_clock if wall_clock is not None else time.time
        self._admin_pool = admin_pool
        self._http = http
        self._boxes: dict[tuple[UUID, BoxKind], BoxRecord] = {}
        self._locks: dict[tuple[UUID, BoxKind], asyncio.Lock] = {}
        self._state_dir = Path(settings.sandbox_data_dir)
        self._volumes_dir = self._state_dir / "volumes"
        self._volumes_file = self._state_dir / "sandbox_volumes.json"
        self._quotas_file = self._state_dir / "sandbox_quotas.json"
        self._volume_timestamps: dict[str, float] = {
            str(k): float(v) for k, v in _read_json(self._volumes_file).items()
        }
        raw_quotas = _read_json(self._quotas_file)
        self._daily_bytes: dict[str, dict[str, int]] = {
            str(day): {str(u): int(val) for u, val in users.items()}
            for day, users in raw_quotas.items()
            if isinstance(users, dict)
        }
        self.alerts: list[dict[str, str]] = []

    def _lock_for(self, key: tuple[UUID, BoxKind]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def _persist_volumes(self) -> None:
        await asyncio.to_thread(_atomic_write_json, self._volumes_file, self._volume_timestamps)

    async def _persist_quotas(self) -> None:
        await asyncio.to_thread(_atomic_write_json, self._quotas_file, self._daily_bytes)

    def get_user_daily_bytes(self, user_key: str, *, day: str | None = None) -> int:
        return self._daily_bytes.get(day or _utc_day(), {}).get(user_key, 0)

    def _check_user_daily_quota(self, user_key: str) -> None:
        used = self.get_user_daily_bytes(user_key)
        if used >= self._settings.daily_egress_bytes_cap:
            raise QuotaExceededError(
                f"Daily network quota exceeded for {user_key}: "
                f"{used} >= {self._settings.daily_egress_bytes_cap} bytes"
            )

    def quota_snapshot(self) -> dict[str, Any]:
        day = _utc_day()
        return {
            "day": day,
            "daily_egress_bytes_cap": self._settings.daily_egress_bytes_cap,
            "workspace_quota_bytes": self._settings.workspace_quota_bytes,
            "volume_retention_days": self._settings.volume_retention_days,
            "cpu_sustained_seconds": self._settings.cpu_sustained_seconds,
            "usage_by_user": dict(self._daily_bytes.get(day, {})),
            "tracked_volumes": len(self._volume_timestamps),
        }

    async def _emit_alert(self, action: str, target: str, detail: str) -> None:
        entry = {
            "action": action,
            "target": target,
            "detail": detail,
            "ts": datetime.now(UTC).isoformat(),
        }
        logger.error("Sandbox admin alert: action=%s target=%s detail=%s", action, target, detail)
        self.alerts.append(entry)
        if len(self.alerts) > 500:
            self.alerts = self.alerts[-500:]
        if self._admin_pool is not None:
            try:
                await admin_store.append_audit(
                    self._admin_pool,
                    "sandbox-manager",
                    action,
                    f"{target}: {detail}"[:400],
                )
            except Exception:
                logger.exception("Failed writing sandbox alert to audit_log")
        webhook = self._settings.admin_alert_webhook.strip()
        if webhook:
            try:
                if self._http is not None:
                    await self._http.post(webhook, json=entry, timeout=10.0)
                else:
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        await client.post(webhook, json=entry)
            except Exception:
                logger.exception("Failed delivering sandbox admin alert webhook")

    async def _touch_volume(self, vol: str) -> None:
        self._volume_timestamps[vol] = self._wall_clock()
        await self._persist_volumes()

    def _loop_image_path(self, vol: str) -> Path:
        return self._volumes_dir / f"{vol}.img"

    def _loop_mount_path(self, vol: str) -> Path:
        return self._volumes_dir / vol

    async def _unmount_loop_volume(self, vol: str, *, strict: bool = False) -> None:
        mnt_path = self._loop_mount_path(vol)
        last_err = ""
        for attempt in range(5):
            check: ExecResponse = await self._runner(
                ["mountpoint", "-q", str(mnt_path)],
                timeout_s=10,
                stdin_bytes=None,
            )
            if check.exit_code != 0:
                return
            umnt: ExecResponse = await self._runner(
                ["umount", str(mnt_path)],
                timeout_s=30,
                stdin_bytes=None,
            )
            if umnt.exit_code == 0:
                return
            last_err = umnt.stderr.strip()
            if attempt < 4:
                await asyncio.sleep(0.3)
        if strict:
            raise SandboxError(
                f"Failed to unmount workspace volume {vol} ({mnt_path}): {last_err}"
            )

    async def _ensure_workspace_volume(self, vol: str) -> str:
        quota_bytes = int(self._settings.workspace_quota_bytes)
        if quota_bytes < MIN_WORKSPACE_QUOTA_BYTES:
            raise SandboxError(
                f"workspace_quota_bytes ({quota_bytes}) must be >= {MIN_WORKSPACE_QUOTA_BYTES}"
            )
        mode = self._settings.workspace_quota_mode
        if mode == "volume":
            size_mb = max(1, quota_bytes // (1024 * 1024))
            res: ExecResponse = await self._runner(
                [DEFAULT_RUNTIME_BIN, "volume", "create", "--opt", f"size={size_mb}m", vol],
                timeout_s=15,
                stdin_bytes=None,
            )
            if res.exit_code != 0:
                raise SandboxError(
                    f"Hard workspace disk quota failed for {vol} (size={size_mb}m): "
                    f"{res.stderr.strip()}; refusing to fall back to unlimited volume"
                )
            insp: ExecResponse = await self._runner(
                [DEFAULT_RUNTIME_BIN, "volume", "inspect", "--format", "{{.Mountpoint}}", vol],
                timeout_s=10,
                stdin_bytes=None,
            )
            if insp.exit_code == 0:
                mp = insp.stdout.strip()
                if mp:
                    def _fix_perms(path_str: str) -> None:
                        p = Path(path_str)
                        if p.is_dir():
                            os.chown(p, 1000, 1000)
                            os.chmod(p, 0o700)

                    try:
                        await asyncio.to_thread(_fix_perms, mp)
                    except OSError as exc:
                        raise SandboxError(
                            f"Failed setting ownership on volume {vol} ({mp}): {exc}"
                        ) from exc
            await self._touch_volume(vol)
            return vol

        img_path = self._loop_image_path(vol)
        mnt_path = self._loop_mount_path(vol)

        def _prepare_dirs() -> bool:
            self._volumes_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self._volumes_dir, 0o700)
            mnt_path.mkdir(parents=True, exist_ok=True)
            os.chmod(mnt_path, 0o700)
            return img_path.exists()

        img_exists = await asyncio.to_thread(_prepare_dirs)
        check_mnt: ExecResponse = await self._runner(
            ["mountpoint", "-q", str(mnt_path)],
            timeout_s=10,
            stdin_bytes=None,
        )
        if check_mnt.exit_code != 0:
            created_img = False
            if not img_exists:
                trunc: ExecResponse = await self._runner(
                    ["truncate", "-s", str(quota_bytes), str(img_path)],
                    timeout_s=15,
                    stdin_bytes=None,
                )
                if trunc.exit_code != 0:
                    await asyncio.to_thread(img_path.unlink, True)
                    raise SandboxError(
                        f"Failed to allocate hard quota image for {vol}: {trunc.stderr.strip()}"
                    )
                mkfs: ExecResponse = await self._runner(
                    ["mkfs.ext4", "-q", "-F", "-m", "0", "-L", "mobius", str(img_path)],
                    timeout_s=60,
                    stdin_bytes=None,
                )
                if mkfs.exit_code != 0:
                    await asyncio.to_thread(img_path.unlink, True)
                    raise SandboxError(
                        f"Failed to format hard quota ext4 image for {vol}: {mkfs.stderr.strip()}"
                    )
                created_img = True

            mnt: ExecResponse = await self._runner(
                ["mount", "-o", "loop,nodev,nosuid", str(img_path), str(mnt_path)],
                timeout_s=30,
                stdin_bytes=None,
            )
            if mnt.exit_code != 0:
                if created_img:
                    await asyncio.to_thread(img_path.unlink, True)
                raise SandboxError(
                    f"Failed to mount hard quota loopback volume {vol}: {mnt.stderr.strip()}; "
                    "refusing to fall back to unlimited volume"
                )
            chown_res: ExecResponse = await self._runner(
                ["chown", "1000:1000", str(mnt_path)],
                timeout_s=10,
                stdin_bytes=None,
            )
            if chown_res.exit_code != 0:
                await self._unmount_loop_volume(vol, strict=False)
                if created_img:
                    await asyncio.to_thread(img_path.unlink, True)
                raise SandboxError(
                    f"Failed to chown hard quota volume {vol}: {chown_res.stderr.strip()}"
                )
            chmod_res: ExecResponse = await self._runner(
                ["chmod", "0700", str(mnt_path)],
                timeout_s=10,
                stdin_bytes=None,
            )
            if chmod_res.exit_code != 0:
                await self._unmount_loop_volume(vol, strict=False)
                if created_img:
                    await asyncio.to_thread(img_path.unlink, True)
                raise SandboxError(
                    f"Failed to chmod hard quota volume {vol}: {chmod_res.stderr.strip()}"
                )

        await self._touch_volume(vol)
        return str(mnt_path)

    async def _delete_workspace_volume(self, vol: str) -> bool:
        if self._settings.workspace_quota_mode == "loop":
            await self._unmount_loop_volume(vol, strict=True)
            img_path = self._loop_image_path(vol)
            mnt_path = self._loop_mount_path(vol)

            def _remove_loop_files() -> bool:
                existed = img_path.exists() or mnt_path.exists()
                img_path.unlink(missing_ok=True)
                try:
                    mnt_path.rmdir()
                except OSError:
                    pass
                return existed

            removed_local = await asyncio.to_thread(_remove_loop_files)
            rm: ExecResponse = await self._runner(
                [DEFAULT_RUNTIME_BIN, "volume", "rm", "-f", vol],
                timeout_s=30,
                stdin_bytes=None,
            )
            return bool(removed_local or rm.exit_code == 0)

        rm = await self._runner(
            [DEFAULT_RUNTIME_BIN, "volume", "rm", "-f", vol],
            timeout_s=30,
            stdin_bytes=None,
        )
        return bool(rm.exit_code == 0)

    async def check_workspace_quota(self, task_id: UUID) -> int:
        """Measure /workspace disk usage and raise QuotaExceededError above quota (spec 20)."""
        cname = container_name(task_id, "sandbox")
        res: ExecResponse = await self._runner(
            build_exec_argv(cname, ["du", "-sb", "/workspace"], 15),
            timeout_s=20,
            stdin_bytes=None,
        )
        if res.exit_code != 0:
            return 0
        first_token = res.stdout.strip().split()[0] if res.stdout.strip() else "0"
        try:
            used_bytes = int(first_token)
        except ValueError:
            return 0
        if used_bytes > self._settings.workspace_quota_bytes:
            await self._emit_alert(
                "sandbox_workspace_quota_exceeded",
                str(task_id),
                f"{used_bytes} > {self._settings.workspace_quota_bytes} bytes",
            )
            raise QuotaExceededError(
                f"Workspace quota exceeded: {used_bytes} > "
                f"{self._settings.workspace_quota_bytes} bytes"
            )
        return used_bytes

    async def ensure(
        self,
        task_id: UUID,
        kind: BoxKind,
        *,
        user_key: str = "global",
    ) -> dict[str, str]:
        self._check_user_daily_quota(user_key)
        key = (task_id, kind)
        async with self._lock_for(key):
            cname = container_name(task_id, kind)
            vol = volume_name(task_id)
            inspect: ExecResponse = await self._runner(
                [DEFAULT_RUNTIME_BIN, "inspect", "-f", "{{.State.Running}}", cname],
                timeout_s=15,
                stdin_bytes=None,
            )
            if inspect.exit_code == 0:
                if inspect.stdout.strip().lower() != "true":
                    if kind == "sandbox" and self._settings.workspace_quota_mode == "loop":
                        await self._ensure_workspace_volume(vol)
                    started: ExecResponse = await self._runner(
                        [DEFAULT_RUNTIME_BIN, "start", cname],
                        timeout_s=30,
                        stdin_bytes=None,
                    )
                    if started.exit_code != 0:
                        raise SandboxError(f"Failed to start {cname}: {started.stderr.strip()}")
            else:
                ws_source: str | None = None
                if kind == "sandbox":
                    ws_source = await self._ensure_workspace_volume(vol)
                run_argv = build_run_argv(
                    self._settings,
                    task_id,
                    kind,
                    workspace_source=ws_source,
                )
                created: ExecResponse = await self._runner(run_argv, timeout_s=60, stdin_bytes=None)
                if created.exit_code != 0:
                    logger.error("Failed to create %s: %s", cname, created.stderr.strip())
                    raise SandboxError(f"Failed to create {cname}: {created.stderr.strip()}")
                if kind == "sandbox":
                    await self._runner(
                        build_exec_argv(cname, ["bash", "-lc", "test -d .git || git init -q"], 30),
                        timeout_s=35,
                        stdin_bytes=None,
                    )

            if kind == "sandbox":
                await self._touch_volume(vol)
            self._boxes[key] = BoxRecord(
                task_id=task_id,
                kind=kind,
                container=cname,
                volume=vol,
                last_used=self._clock(),
                user_key=user_key,
            )
            return {"container": cname, "volume": vol, "status": "running"}

    async def exec_cmd(
        self,
        task_id: UUID,
        kind: BoxKind,
        req: ExecRequest,
        *,
        user_key: str | None = None,
    ) -> ExecResponse:
        key = (task_id, kind)
        rec = self._boxes.get(key)
        effective_user = user_key or (rec.user_key if rec is not None else "global")
        self._check_user_daily_quota(effective_user)
        if kind == "sandbox":
            await self.check_workspace_quota(task_id)

        cname = container_name(task_id, kind)
        stdin_bytes = base64.b64decode(req.stdin_b64) if req.stdin_b64 is not None else None
        exec_argv = build_exec_argv(cname, req.argv, req.timeout_s)
        res: ExecResponse = await self._runner(
            exec_argv,
            timeout_s=req.timeout_s,
            stdin_bytes=stdin_bytes,
        )
        if rec is not None:
            rec.last_used = self._clock()
        if kind == "sandbox":
            await self._touch_volume(volume_name(task_id))
        return res

    async def destroy(self, task_id: UUID, kind: BoxKind, *, remove_volume: bool = False) -> bool:
        key = (task_id, kind)
        async with self._lock_for(key):
            cname = container_name(task_id, kind)
            vol = volume_name(task_id)
            rm: ExecResponse = await self._runner(
                [DEFAULT_RUNTIME_BIN, "rm", "-f", cname],
                timeout_s=30,
                stdin_bytes=None,
            )
            if kind == "sandbox":
                if remove_volume:
                    await self._delete_workspace_volume(vol)
                    self._volume_timestamps.pop(vol, None)
                    await self._persist_volumes()
                elif self._settings.workspace_quota_mode == "loop":
                    await self._unmount_loop_volume(vol, strict=False)
            self._boxes.pop(key, None)
            return rm.exit_code == 0

    async def reap_idle(self) -> int:
        """Stop/remove VMs idle past idle_vm_seconds while preserving workspace volumes."""
        now = self._clock()
        removed = 0
        for _key, rec in list(self._boxes.items()):
            if now - rec.last_used >= self._settings.idle_vm_seconds:
                await self.destroy(rec.task_id, rec.kind, remove_volume=False)
                removed += 1
        return removed

    async def reap_expired_volumes(self) -> int:
        """Delete workspace volumes unused past volume_retention_days (spec 20)."""
        cutoff = self._wall_clock() - (self._settings.volume_retention_days * 86400)
        active_vols = {rec.volume for rec in self._boxes.values() if rec.kind == "sandbox"}
        all_vols = set(self._volume_timestamps.keys())
        if self._settings.workspace_quota_mode == "loop":
            def _list_loop_imgs() -> list[str]:
                if not self._volumes_dir.is_dir():
                    return []
                return [p.stem for p in self._volumes_dir.glob("mobius-*.img")]

            for v in await asyncio.to_thread(_list_loop_imgs):
                all_vols.add(v)
                if v not in self._volume_timestamps:
                    self._volume_timestamps[v] = self._wall_clock()
        else:
            listed: ExecResponse = await self._runner(
                [DEFAULT_RUNTIME_BIN, "volume", "ls", "-q"],
                timeout_s=15,
                stdin_bytes=None,
            )
            if listed.exit_code == 0:
                for line in listed.stdout.splitlines():
                    v = line.strip()
                    if v.startswith("mobius-"):
                        all_vols.add(v)
                        if v not in self._volume_timestamps:
                            self._volume_timestamps[v] = self._wall_clock()

        removed = 0
        for vol in sorted(all_vols):
            if vol in active_vols:
                continue
            last_used = self._volume_timestamps.get(vol, self._wall_clock())
            if last_used <= cutoff:
                deleted = await self._delete_workspace_volume(vol)
                if deleted or vol in self._volume_timestamps:
                    self._volume_timestamps.pop(vol, None)
                    removed += 1
                    logger.info("Pruned expired sandbox volume %s", vol)
        await self._persist_volumes()
        return removed

    async def sample_resources(self) -> dict[str, int]:
        """Sample container network I/O and CPU via nerdctl stats (spec 23 guards)."""
        day = _utc_day()
        day_bucket = self._daily_bytes.setdefault(day, {})
        now = self._clock()
        quota_kills = 0
        cpu_kills = 0
        exceeded_users: set[str] = set()

        for _key, rec in list(self._boxes.items()):
            stats_res: ExecResponse = await self._runner(
                [
                    DEFAULT_RUNTIME_BIN,
                    "stats",
                    "--no-stream",
                    "--format",
                    "{{json .}}",
                    rec.container,
                ],
                timeout_s=15,
                stdin_bytes=None,
            )
            if stats_res.exit_code != 0 or not stats_res.stdout.strip():
                continue
            try:
                payload = json.loads(stats_res.stdout.strip().splitlines()[0])
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue

            # 1) Daily per-user network byte cap (2 GB/day default).
            total_net = parse_net_io(str(payload.get("NetIO", "0B / 0B")))
            if total_net >= rec.last_net_bytes:
                delta = total_net - rec.last_net_bytes
            else:
                delta = total_net
            rec.last_net_bytes = total_net
            if delta > 0:
                day_bucket[rec.user_key] = day_bucket.get(rec.user_key, 0) + delta
            if day_bucket.get(rec.user_key, 0) >= self._settings.daily_egress_bytes_cap:
                exceeded_users.add(rec.user_key)

            # 2) Continuous full CPU limit (10 min sustained >= threshold -> kill + alert).
            cpu_pct = parse_cpu_percent(str(payload.get("CPUPerc", "0%")))
            normalized = cpu_pct / max(0.01, self._settings.cpu_limit * 100.0)
            threshold = self._settings.cpu_high_threshold_percent / 100.0
            if normalized >= threshold:
                if rec.high_cpu_since is None:
                    rec.high_cpu_since = now
                elif now - rec.high_cpu_since >= self._settings.cpu_sustained_seconds:
                    await self.destroy(rec.task_id, rec.kind, remove_volume=False)
                    cpu_kills += 1
                    await self._emit_alert(
                        "sandbox_cpu_limit_killed",
                        rec.container,
                        f"Sustained CPU {cpu_pct:.1f}% for {int(now - rec.high_cpu_since)}s",
                    )
            else:
                rec.high_cpu_since = None

        await self._persist_quotas()

        for user_key in exceeded_users:
            used = day_bucket.get(user_key, 0)
            await self._emit_alert(
                "sandbox_data_quota_exceeded",
                user_key,
                f"Used {used} bytes >= cap {self._settings.daily_egress_bytes_cap} bytes on {day}",
            )
            for _key, rec in list(self._boxes.items()):
                if rec.user_key == user_key:
                    await self.destroy(rec.task_id, rec.kind, remove_volume=False)
                    quota_kills += 1

        return {"quota_kills": quota_kills, "cpu_kills": cpu_kills}


def create_manager_app(
    settings: Settings,
    *,
    run_preflight: bool = True,
    controller: RuntimeController | None = None,
) -> FastAPI:
    """Create the sandbox-manager FastAPI application."""
    register_secrets(settings.secret_values())
    ctrl = controller if controller is not None else RuntimeController(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        http_client: httpx.AsyncClient | None = None
        admin_pool: asyncpg.Pool | None = None
        if settings.admin_alert_webhook.strip():
            http_client = httpx.AsyncClient(timeout=10.0)
            ctrl._http = http_client
        if settings.database_url and not settings.database_url.startswith("unused://"):
            try:
                admin_pool = await db.create_pool(settings.database_url, min_size=1, max_size=2)
                ctrl._admin_pool = admin_pool
            except Exception:
                logger.exception("Failed connecting sandbox-manager audit DB pool")

        if run_preflight:
            await kata_preflight(settings)
            await network_preflight(settings)

        async def _reaper_loop() -> None:
            last_vol_reap = 0.0
            while True:
                await asyncio.sleep(30)
                try:
                    await ctrl.sample_resources()
                    await ctrl.reap_idle()
                    now = time.monotonic()
                    if now - last_vol_reap >= 3600:
                        last_vol_reap = now
                        await ctrl.reap_expired_volumes()
                except Exception:
                    logger.exception("Sandbox maintenance loop error")

        reaper = asyncio.create_task(_reaper_loop())
        try:
            yield
        finally:
            reaper.cancel()
            if http_client is not None:
                await http_client.aclose()
            if admin_pool is not None:
                await admin_pool.close()

    app = FastAPI(title="mobius-sandbox-manager", lifespan=lifespan)
    app.state.controller = ctrl

    def _verify_token(authorization: str | None = Header(default=None)) -> None:
        expected = settings.sandbox_token.get_secret_value()
        if not expected:
            raise HTTPException(status_code=401, detail="Sandbox token not configured")
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing bearer token")
        provided = authorization[7:].strip()
        if not hmac.compare_digest(provided, expected):
            raise HTTPException(status_code=401, detail="Invalid sandbox token")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/box/{task_id}/{kind}/ensure", dependencies=[Depends(_verify_token)])
    async def box_ensure(
        task_id: UUID,
        kind: BoxKind,
        x_mobius_user_id: str | None = Header(default=None),
    ) -> dict[str, str]:
        try:
            return await ctrl.ensure(task_id, kind, user_key=(x_mobius_user_id or "global").strip())
        except QuotaExceededError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except SandboxError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post(
        "/box/{task_id}/{kind}/exec",
        response_model=ExecResponse,
        dependencies=[Depends(_verify_token)],
    )
    async def box_exec(
        task_id: UUID,
        kind: BoxKind,
        body: ExecRequest,
        x_mobius_user_id: str | None = Header(default=None),
    ) -> ExecResponse:
        try:
            uid = x_mobius_user_id.strip() if x_mobius_user_id else None
            return await ctrl.exec_cmd(task_id, kind, body, user_key=uid)
        except QuotaExceededError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except SandboxError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.delete(
        "/box/{task_id}/{kind}",
        response_model=DeleteResponse,
        dependencies=[Depends(_verify_token)],
    )
    async def box_delete(
        task_id: UUID,
        kind: BoxKind,
        remove_volume: bool = False,
    ) -> DeleteResponse:
        removed = await ctrl.destroy(task_id, kind, remove_volume=remove_volume)
        return DeleteResponse(removed=removed)

    @app.get("/admin/alerts", dependencies=[Depends(_verify_token)])
    async def admin_alerts() -> list[dict[str, str]]:
        return list(ctrl.alerts)

    @app.get("/admin/quotas", dependencies=[Depends(_verify_token)])
    async def admin_quotas() -> dict[str, Any]:
        return ctrl.quota_snapshot()

    return app


def main() -> None:
    configure_logging()
    settings = Settings(
        database_url=os.environ.get("MOBIUS_DATABASE_URL", "unused://"),
    )
    app = create_manager_app(settings, run_preflight=True)
    uvicorn.run(
        app,
        host=settings.sandbox_bind_host,
        port=settings.sandbox_bind_port,
        ssl_certfile=settings.sandbox_tls_cert or None,
        ssl_keyfile=settings.sandbox_tls_key or None,
    )


if __name__ == "__main__":
    main()
