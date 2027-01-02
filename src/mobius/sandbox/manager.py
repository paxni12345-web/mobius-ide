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
import signal
import socket
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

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
_INLINE_STDIN_MAX_BYTES = 48 * 1024  # 64 KiB base64, safely under Linux MAX_ARG_STRLEN
_CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{12,64}$")
_STDERR_TAIL_BYTES = 2048
_NERDCTL_EXEC_EXIT_RE = re.compile(
    r'(?:level=fatal\s+msg="exec failed with exit code (\d+)"'
    r"|FATA\[\d+\]\s+exec failed with exit code (\d+))\s*$"
)
_SHIM_PROC_MARKERS = ("containerd-shim", "qemu-system", "cloud-hypervisor", "virtiofsd")
_UNRESPONSIVE_RUNTIME_ERROR_MARKERS = (
    "is paused",
    "task is paused",
    "not running",
    "no running task",
    "stopped state",
    "cannot exec in",
    "status unknown",
    "state is unknown",
    "failed to create shim",
)

_STDIN_INLINE_PY = (
    "import base64, subprocess, sys\n"
    "data = base64.b64decode(sys.argv[1])\n"
    "proc = subprocess.run(sys.argv[2:], input=data)\n"
    "sys.exit(proc.returncode)\n"
)
_STDIN_WRITE_CHUNK_PY = (
    "import base64, os, sys\n"
    "path, mode = sys.argv[1], sys.argv[2]\n"
    "data = base64.b64decode(sys.argv[3])\n"
    "flags = os.O_WRONLY | (os.O_CREAT | os.O_TRUNC if mode == 'w' else os.O_APPEND)\n"
    "fd = os.open(path, flags, 0o600)\n"
    "with os.fdopen(fd, 'wb') as f:\n"
    "  f.write(data)\n"
)
_STDIN_FILE_PY = (
    "import os, subprocess, sys\n"
    "path = sys.argv[1]\n"
    "with open(path, 'rb') as f:\n"
    "  try:\n"
    "    os.unlink(path)\n"
    "  except OSError:\n"
    "    pass\n"
    "  proc = subprocess.run(sys.argv[2:], stdin=f)\n"
    "sys.exit(proc.returncode)\n"
)
_REAP_STRAY_PROCS_PY = (
    "import os, pathlib, signal\n"
    "me = os.getpid()\n"
    "keep = {1, me}\n"
    "cur = me\n"
    "seen = set()\n"
    "while cur > 1 and cur not in seen:\n"
    "  seen.add(cur)\n"
    "  try:\n"
    "    stat = pathlib.Path(f'/proc/{cur}/stat').read_text()\n"
    "    ppid = int(stat[stat.rindex(')') + 2:].split()[1])\n"
    "  except (OSError, ValueError, IndexError):\n"
    "    break\n"
    "  keep.add(ppid)\n"
    "  cur = ppid\n"
    "for entry in os.listdir('/proc'):\n"
    "  if not entry.isdigit():\n"
    "    continue\n"
    "  pid = int(entry)\n"
    "  if pid in keep:\n"
    "    continue\n"
    "  try:\n"
    "    os.kill(pid, signal.SIGKILL)\n"
    "  except OSError:\n"
    "    pass\n"
    "print('MOBIUS_HEALTH_OK')\n"
)

BoxKind = Literal["sandbox", "browser"]
RunnerFn = Callable[..., Any]


class QuotaExceededError(SandboxError):
    """Raised when workspace disk quota or daily per-user network quota is exceeded."""


class _SandboxUnresponsiveError(SandboxError):
    """Raised when a sandbox fails a health/quota exec because its runtime is wedged."""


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
    container_id: str = ""
    restart_gen: int = 0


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


def build_exec_argv(
    cname: str,
    argv: list[str],
    timeout_s: int,
    *,
    interactive: bool = False,
) -> list[str]:
    """Build nerdctl exec command wrapped in timeout -k 2 (omits -i unless interactive)."""
    cmd = [DEFAULT_RUNTIME_BIN, "exec"]
    if interactive:
        cmd.append("-i")
    cmd.extend([cname, "timeout", "-k", "2", str(timeout_s), *argv])
    return cmd


def _kill_container_shim_processes(container_id: str) -> list[int]:
    """Send SIGKILL to wedged Kata shim/VMM processes matching an exact hex container ID."""
    if not _CONTAINER_ID_RE.fullmatch(container_id):
        return []
    killed: list[int] = []
    cid_bytes = container_id.encode("ascii")
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return []
    for entry in os.listdir(proc_dir):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        try:
            cmdline = (proc_dir / entry / "cmdline").read_bytes()
        except OSError:
            continue
        if cid_bytes not in cmdline:
            continue
        cmdline_text = cmdline.decode("utf-8", errors="ignore")
        if not any(marker in cmdline_text for marker in _SHIM_PROC_MARKERS):
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except OSError:
            continue
    return killed


def _parse_nerdctl_exec_exit_code(stderr_tail: str) -> int | None:
    """Extract guest exit code from nerdctl's trailing fatal exec line."""
    for line in reversed(stderr_tail.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        match = _NERDCTL_EXEC_EXIT_RE.search(stripped)
        if match is None:
            return None
        code_str = match.group(1) or match.group(2)
        code = int(code_str)
        return code if code > 0 else None
    return None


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

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    err_tail = bytearray()

    async def _read_capped(
        stream: asyncio.StreamReader | None,
        chunks: list[bytes],
        tail: bytearray | None = None,
    ) -> None:
        if stream is None:
            return
        total = 0
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            remaining = MAX_OUTPUT_BYTES - total
            if remaining > 0:
                chunks.append(chunk[:remaining])
                total += min(len(chunk), remaining)
            if tail is not None:
                if len(chunk) >= _STDERR_TAIL_BYTES:
                    tail[:] = chunk[-_STDERR_TAIL_BYTES:]
                else:
                    tail.extend(chunk)
                    overflow = len(tail) - _STDERR_TAIL_BYTES
                    if overflow > 0:
                        del tail[:overflow]

    timed_out = False
    out_task = asyncio.create_task(_read_capped(proc.stdout, out_chunks))
    err_task = asyncio.create_task(_read_capped(proc.stderr, err_chunks, err_tail))
    try:
        if stdin_bytes is not None and proc.stdin is not None:
            proc.stdin.write(stdin_bytes)
            await proc.stdin.drain()
            proc.stdin.close()
        try:
            exit_code = await asyncio.wait_for(proc.wait(), timeout=timeout_s + 8)
        except TimeoutError:
            timed_out = True
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                exit_code = await asyncio.wait_for(proc.wait(), timeout=5.0)
            except TimeoutError:
                exit_code = -9
        drain_timeout = 2.0 if timed_out else 10.0
        try:
            await asyncio.wait_for(asyncio.gather(out_task, err_task), timeout=drain_timeout)
        except TimeoutError:
            out_task.cancel()
            err_task.cancel()
            await asyncio.gather(out_task, err_task, return_exceptions=True)
    except Exception:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except TimeoutError:
                pass
        out_task.cancel()
        err_task.cancel()
        await asyncio.gather(out_task, err_task, return_exceptions=True)
        raise

    stdout_b = b"".join(out_chunks)
    stderr_b = b"".join(err_chunks)
    stderr_text = stderr_b.decode("utf-8", errors="replace")
    err_tail_text = bytes(err_tail).decode("utf-8", errors="replace")
    nerdctl_exec_code: int | None = None
    if exit_code == 1 and not timed_out:
        nerdctl_exec_code = _parse_nerdctl_exec_exit_code(err_tail_text)
        if nerdctl_exec_code is not None:
            exit_code = nerdctl_exec_code

    if (
        exit_code in (124, 137, -9)
        or nerdctl_exec_code == 9
        or (
            exit_code != 0
            and nerdctl_exec_code is None
            and "signal: killed" in err_tail_text.lower()
        )
    ):
        timed_out = True

    return ExecResponse(
        exit_code=int(exit_code),
        stdout=stdout_b.decode("utf-8", errors="replace"),
        stderr=stderr_text,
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

    async def _force_remove_container(self, cname: str, container_id: str = "") -> ExecResponse:
        """Remove container; if removal fails or times out, kill wedged shim/VMM and retry."""
        rm: ExecResponse = await self._runner(
            [DEFAULT_RUNTIME_BIN, "rm", "-f", cname],
            timeout_s=15,
            stdin_bytes=None,
        )
        if rm.exit_code == 0 and not rm.timed_out:
            return rm

        cid = container_id.strip()
        if not cid:
            insp: ExecResponse = await self._runner(
                [DEFAULT_RUNTIME_BIN, "inspect", "-f", "{{.ID}}", cname],
                timeout_s=8,
                stdin_bytes=None,
            )
            if insp.exit_code == 0 and not insp.timed_out:
                cid = insp.stdout.strip().splitlines()[-1].strip() if insp.stdout.strip() else ""
        if cid:
            killed = await asyncio.to_thread(_kill_container_shim_processes, cid)
            if killed:
                logger.warning(
                    "Killed wedged shim/VMM PIDs %s for %s (%s)", killed, cname, cid[:12]
                )
                for attempt in range(3):
                    await asyncio.sleep(0.5 if attempt == 0 else 1.0)
                    rm = await self._runner(
                        [DEFAULT_RUNTIME_BIN, "rm", "-f", cname],
                        timeout_s=15,
                        stdin_bytes=None,
                    )
                    if rm.exit_code == 0 and not rm.timed_out:
                        break
        return rm

    async def _exec_with_stdin(
        self,
        cname: str,
        argv: list[str],
        timeout_s: int,
        stdin_bytes: bytes,
    ) -> ExecResponse:
        """Deliver stdin without nerdctl exec -i so Kata receives reliable guest-side EOF."""
        if len(stdin_bytes) <= _INLINE_STDIN_MAX_BYTES:
            b64 = base64.b64encode(stdin_bytes).decode("ascii")
            res: ExecResponse = await self._runner(
                build_exec_argv(cname, ["python3", "-c", _STDIN_INLINE_PY, b64, *argv], timeout_s),
                timeout_s=timeout_s,
                stdin_bytes=None,
            )
            return res

        tmp_path = f"/tmp/.mobius-stdin-{uuid4().hex}"  # noqa: S108
        for offset in range(0, len(stdin_bytes), _INLINE_STDIN_MAX_BYTES):
            chunk = stdin_bytes[offset : offset + _INLINE_STDIN_MAX_BYTES]
            mode = "w" if offset == 0 else "a"
            b64 = base64.b64encode(chunk).decode("ascii")
            stage_res: ExecResponse = await self._runner(
                build_exec_argv(
                    cname,
                    ["python3", "-c", _STDIN_WRITE_CHUNK_PY, tmp_path, mode, b64],
                    15,
                ),
                timeout_s=15,
                stdin_bytes=None,
            )
            if stage_res.exit_code != 0 or stage_res.timed_out:
                await self._runner(
                    build_exec_argv(cname, ["rm", "-f", tmp_path], 5),
                    timeout_s=5,
                    stdin_bytes=None,
                )
                return stage_res

        run_res: ExecResponse = await self._runner(
            build_exec_argv(cname, ["python3", "-c", _STDIN_FILE_PY, tmp_path, *argv], timeout_s),
            timeout_s=timeout_s,
            stdin_bytes=None,
        )
        return run_res

    async def _create_and_verify_box_locked(
        self,
        task_id: UUID,
        kind: BoxKind,
        *,
        user_key: str,
    ) -> BoxRecord:
        """Create container (preserving existing volume) and verify it responds to exec."""
        key = (task_id, kind)
        cname = container_name(task_id, kind)
        vol = volume_name(task_id)
        prev = self._boxes.get(key)
        last_err = ""

        for attempt in range(2):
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
            if created.exit_code != 0 or created.timed_out:
                last_err = created.stderr.strip() or created.stdout.strip() or "create timed out"
                logger.error("Failed to create %s (attempt %d): %s", cname, attempt + 1, last_err)
                await self._force_remove_container(cname, prev.container_id if prev else "")
                if attempt == 0:
                    continue
                raise SandboxError(f"Failed to create {cname}: {last_err}")

            out_lines = created.stdout.strip().splitlines()
            raw_id = out_lines[-1].strip() if out_lines else ""
            cid = raw_id if _CONTAINER_ID_RE.fullmatch(raw_id) else ""

            if kind == "sandbox":
                probe: ExecResponse = await self._runner(
                    build_exec_argv(cname, ["bash", "-lc", "test -d .git || git init -q"], 15),
                    timeout_s=15,
                    stdin_bytes=None,
                )
            else:
                probe = await self._runner(
                    build_exec_argv(cname, ["true"], 10),
                    timeout_s=10,
                    stdin_bytes=None,
                )
            if probe.exit_code == 0 and not probe.timed_out:
                next_gen = (prev.restart_gen + 1) if prev is not None else 1
                rec = BoxRecord(
                    task_id=task_id,
                    kind=kind,
                    container=cname,
                    volume=vol,
                    last_used=self._clock(),
                    user_key=user_key,
                    container_id=cid,
                    restart_gen=next_gen,
                )
                self._boxes[key] = rec
                return rec

            last_err = probe.stderr.strip() or probe.stdout.strip() or f"exit={probe.exit_code}"
            logger.warning(
                "Newly created %s failed readiness probe (attempt %d, timed_out=%s): %s",
                cname,
                attempt + 1,
                probe.timed_out,
                last_err,
            )
            await self._force_remove_container(cname, cid)

        raise SandboxError(f"Failed to initialize healthy box {cname}: {last_err}")

    async def _restart_box(
        self,
        task_id: UUID,
        kind: BoxKind,
        *,
        user_key: str,
        expected_gen: int | None = None,
    ) -> BoxRecord | None:
        """Force-remove a wedged container and recreate it while preserving /workspace data."""
        key = (task_id, kind)
        async with self._lock_for(key):
            rec = self._boxes.get(key)
            if expected_gen is not None and rec is not None and rec.restart_gen != expected_gen:
                return rec
            cname = container_name(task_id, kind)
            cid = rec.container_id if rec is not None else ""
            logger.warning("Restarting unresponsive box %s (cid=%s)", cname, cid[:12])
            await self._force_remove_container(cname, cid)
            new_rec = await self._create_and_verify_box_locked(task_id, kind, user_key=user_key)
            if kind == "sandbox":
                await self._touch_volume(volume_name(task_id))
            return new_rec

    async def _recover_after_timeout(
        self,
        task_id: UUID,
        kind: BoxKind,
        timed_out_res: ExecResponse,
        *,
        user_key: str,
        expected_gen: int | None,
    ) -> None:
        """Two-stage self-healing after timeout: reap stray procs, else restart the box."""
        cname = container_name(task_id, kind)
        if kind == "sandbox" and timed_out_res.exit_code >= 0:
            reap: ExecResponse = await self._runner(
                build_exec_argv(cname, ["python3", "-c", _REAP_STRAY_PROCS_PY], 5),
                timeout_s=5,
                stdin_bytes=None,
            )
            if reap.exit_code == 0 and not reap.timed_out and "MOBIUS_HEALTH_OK" in reap.stdout:
                logger.info("Recovered %s after timeout by reaping stray guest processes", cname)
                return
            logger.warning(
                "Stray-process cleanup probe failed for %s (exit=%d, timed_out=%s); restarting",
                cname,
                reap.exit_code,
                reap.timed_out,
            )

        try:
            await self._restart_box(
                task_id,
                kind,
                user_key=user_key,
                expected_gen=expected_gen,
            )
        except SandboxError as exc:
            await self._emit_alert("sandbox_recovery_failed", cname, str(exc))

    async def check_workspace_quota(self, task_id: UUID) -> int:
        """Measure /workspace disk usage and raise QuotaExceededError above quota (spec 20)."""
        cname = container_name(task_id, "sandbox")
        res: ExecResponse = await self._runner(
            build_exec_argv(cname, ["du", "-sb", "/workspace"], 15),
            timeout_s=15,
            stdin_bytes=None,
        )
        err_low = res.stderr.lstrip().lower()
        runtime_unresponsive = (
            res.exit_code != 0
            and not err_low.startswith("du:")
            and any(marker in err_low for marker in _UNRESPONSIVE_RUNTIME_ERROR_MARKERS)
        )
        if res.timed_out or res.exit_code < 0 or runtime_unresponsive:
            raise _SandboxUnresponsiveError(
                f"Workspace quota check failed for {cname} "
                f"(exit={res.exit_code}, timed_out={res.timed_out}): "
                f"{res.stderr.strip()[:200]}"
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
            prev = self._boxes.get(key)
            inspect: ExecResponse = await self._runner(
                [DEFAULT_RUNTIME_BIN, "inspect", "-f", "{{.State.Running}}", cname],
                timeout_s=15,
                stdin_bytes=None,
            )
            healthy_existing = False
            if inspect.exit_code == 0 and not inspect.timed_out:
                if inspect.stdout.strip().lower() != "true":
                    if kind == "sandbox" and self._settings.workspace_quota_mode == "loop":
                        await self._ensure_workspace_volume(vol)
                    started: ExecResponse = await self._runner(
                        [DEFAULT_RUNTIME_BIN, "start", cname],
                        timeout_s=30,
                        stdin_bytes=None,
                    )
                    if started.exit_code == 0 and not started.timed_out:
                        healthy_existing = True
                    else:
                        logger.warning(
                            "Failed to start %s (%s); recreating",
                            cname,
                            started.stderr.strip(),
                        )
                        await self._force_remove_container(cname, prev.container_id if prev else "")
                else:
                    probe: ExecResponse = await self._runner(
                        build_exec_argv(cname, ["true"], 10),
                        timeout_s=10,
                        stdin_bytes=None,
                    )
                    if probe.exit_code == 0 and not probe.timed_out:
                        healthy_existing = True
                    else:
                        logger.warning(
                            "Existing box %s failed health probe (exit=%d, timed_out=%s); "
                            "recreating",
                            cname,
                            probe.exit_code,
                            probe.timed_out,
                        )
                        await self._force_remove_container(cname, prev.container_id if prev else "")
            elif inspect.timed_out:
                await self._force_remove_container(cname, prev.container_id if prev else "")

            if healthy_existing:
                self._boxes[key] = BoxRecord(
                    task_id=task_id,
                    kind=kind,
                    container=cname,
                    volume=vol,
                    last_used=self._clock(),
                    user_key=user_key,
                    last_net_bytes=prev.last_net_bytes if prev is not None else 0,
                    high_cpu_since=prev.high_cpu_since if prev is not None else None,
                    container_id=prev.container_id if prev is not None else "",
                    restart_gen=prev.restart_gen if prev is not None else 0,
                )
            else:
                await self._create_and_verify_box_locked(task_id, kind, user_key=user_key)

            if kind == "sandbox":
                await self._touch_volume(vol)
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
        if rec is not None:
            rec.last_used = self._clock()
        start_gen = rec.restart_gen if rec is not None else 0

        if kind == "sandbox":
            try:
                await self.check_workspace_quota(task_id)
            except _SandboxUnresponsiveError:
                await self._restart_box(
                    task_id,
                    kind,
                    user_key=effective_user,
                    expected_gen=start_gen,
                )
                rec = self._boxes.get(key)
                start_gen = rec.restart_gen if rec is not None else 0
                try:
                    await self.check_workspace_quota(task_id)
                except _SandboxUnresponsiveError as exc:
                    raise SandboxError(str(exc)) from exc

        cname = container_name(task_id, kind)
        stdin_bytes = base64.b64decode(req.stdin_b64) if req.stdin_b64 is not None else None
        if stdin_bytes is not None:
            res: ExecResponse = await self._exec_with_stdin(
                cname,
                req.argv,
                req.timeout_s,
                stdin_bytes,
            )
        else:
            exec_argv = build_exec_argv(cname, req.argv, req.timeout_s)
            res = await self._runner(
                exec_argv,
                timeout_s=req.timeout_s,
                stdin_bytes=None,
            )

        if res.timed_out:
            await self._recover_after_timeout(
                task_id,
                kind,
                res,
                user_key=effective_user,
                expected_gen=start_gen,
            )
            rec = self._boxes.get(key)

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
            rec = self._boxes.get(key)
            rm: ExecResponse = await self._force_remove_container(
                cname,
                rec.container_id if rec is not None else "",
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
