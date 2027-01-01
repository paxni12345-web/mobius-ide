"""Isolated sandbox-manager service using nerdctl + Kata Containers (specs 05, 20, 22, 23).

This is the ONLY service permitted to touch container runtime sockets/devices.
API and worker containers never mount docker.sock or containerd.sock.
Kata runtime is mandatory; there is NO fallback to runc.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import os
import platform
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from mobius.config import Settings
from mobius.errors import SandboxError
from mobius.logging import configure_logging, register_secrets

logger = logging.getLogger(__name__)

MAX_OUTPUT_BYTES = 1024 * 1024  # 1 MB cap per spec 05
DEFAULT_RUNTIME_BIN = "nerdctl"
KATA_RUNTIME = "io.containerd.kata.v2"

BoxKind = Literal["sandbox", "browser"]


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


def container_name(task_id: UUID, kind: BoxKind) -> str:
    """Return fixed container name per task and kind."""
    return f"mobius-{task_id}" if kind == "sandbox" else f"mobius-br-{task_id}"


def volume_name(task_id: UUID) -> str:
    """Return fixed workspace volume name per task."""
    return f"mobius-{task_id}"


def build_run_argv(settings: Settings, task_id: UUID, kind: BoxKind) -> list[str]:
    """Build immutable nerdctl + Kata run arguments (request cannot override flags/images)."""
    cname = container_name(task_id, kind)
    vol = volume_name(task_id)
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
        "--memory",
        "2g",
        "--cpus",
        "2",
        "--pids-limit",
        "256",
        "--user",
        "1000:1000",
    ]
    if kind == "sandbox":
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
            f"{vol}:/workspace",
            "-w",
            "/workspace",
            settings.sandbox_image,
        ]
    return [
        *base,
        "--network",
        settings.browser_network,
        "--env",
        f"MOBIUS_EGRESS_PROXY={settings.egress_proxy}",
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


async def kata_preflight(
    settings: Settings,
    *,
    kvm_path: Path = Path("/dev/kvm"),
    host_kernel: str | None = None,
    runner: object | None = None,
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
    if runner is not None and callable(runner):
        res: ExecResponse = await runner(argv, timeout_s=30, stdin_bytes=None)
    else:
        res = await _run_capped_subprocess(argv, timeout_s=30)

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
    runner: object | None = None,
) -> None:
    """Verify sandbox container cannot reach host, internal IP, or cloud metadata (spec 23)."""
    probe_code = (
        "import socket, sys\n"
        f"targets = [({settings.internal_check_host!r}, 80), "
        f"({settings.metadata_check_ip!r}, 80), ('127.0.0.1', 5432)]\n"
        "for host, port in targets:\n"
        "  try:\n"
        "    s = socket.create_connection((host, port), timeout=1.5)\n"
        "    s.close()\n"
        "    print(f'LEAK:{host}:{port}', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "  except OSError:\n"
        "    pass\n"
        "print('OK')\n"
    )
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
    if runner is not None and callable(runner):
        res: ExecResponse = await runner(argv, timeout_s=30, stdin_bytes=None)
    else:
        res = await _run_capped_subprocess(argv, timeout_s=30)

    if res.exit_code != 0 or "OK" not in res.stdout:
        raise SandboxError(f"Sandbox network preflight failed: {res.stderr.strip()}")


class RuntimeController:
    """Manages Kata container lifecycles, idle VM eviction, and 30-day volume pruning."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._boxes: dict[tuple[UUID, BoxKind], BoxRecord] = {}
        self._locks: dict[tuple[UUID, BoxKind], asyncio.Lock] = {}

    def _lock_for(self, key: tuple[UUID, BoxKind]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def ensure(self, task_id: UUID, kind: BoxKind) -> dict[str, str]:
        key = (task_id, kind)
        async with self._lock_for(key):
            cname = container_name(task_id, kind)
            vol = volume_name(task_id)
            inspect = await _run_capped_subprocess(
                [DEFAULT_RUNTIME_BIN, "inspect", "-f", "{{.State.Running}}", cname],
                timeout_s=15,
            )
            if inspect.exit_code == 0:
                if inspect.stdout.strip().lower() != "true":
                    started = await _run_capped_subprocess(
                        [DEFAULT_RUNTIME_BIN, "start", cname],
                        timeout_s=30,
                    )
                    if started.exit_code != 0:
                        raise SandboxError(f"Failed to start {cname}: {started.stderr.strip()}")
            else:
                if kind == "sandbox":
                    await _run_capped_subprocess(
                        [
                            DEFAULT_RUNTIME_BIN,
                            "volume",
                            "create",
                            "--opt",
                            "size=2g",
                            vol,
                        ],
                        timeout_s=15,
                    )
                run_argv = build_run_argv(self._settings, task_id, kind)
                created = await _run_capped_subprocess(run_argv, timeout_s=60)
                if created.exit_code != 0:
                    raise SandboxError(f"Failed to create {cname}: {created.stderr.strip()}")
                if kind == "sandbox":
                    await _run_capped_subprocess(
                        build_exec_argv(
                            cname,
                            ["bash", "-lc", "test -d .git || git init -q"],
                            30,
                        ),
                        timeout_s=35,
                    )

            self._boxes[key] = BoxRecord(
                task_id=task_id,
                kind=kind,
                container=cname,
                volume=vol,
                last_used=time.monotonic(),
            )
            return {"container": cname, "volume": vol, "status": "running"}

    async def exec_cmd(self, task_id: UUID, kind: BoxKind, req: ExecRequest) -> ExecResponse:
        key = (task_id, kind)
        cname = container_name(task_id, kind)
        stdin_bytes = base64.b64decode(req.stdin_b64) if req.stdin_b64 is not None else None
        exec_argv = build_exec_argv(cname, req.argv, req.timeout_s)
        res = await _run_capped_subprocess(
            exec_argv, timeout_s=req.timeout_s, stdin_bytes=stdin_bytes
        )
        rec = self._boxes.get(key)
        if rec is not None:
            rec.last_used = time.monotonic()
        return res

    async def destroy(self, task_id: UUID, kind: BoxKind, *, remove_volume: bool = False) -> bool:
        key = (task_id, kind)
        async with self._lock_for(key):
            cname = container_name(task_id, kind)
            vol = volume_name(task_id)
            rm = await _run_capped_subprocess(
                [DEFAULT_RUNTIME_BIN, "rm", "-f", cname],
                timeout_s=30,
            )
            if remove_volume and kind == "sandbox":
                await _run_capped_subprocess(
                    [DEFAULT_RUNTIME_BIN, "volume", "rm", "-f", vol],
                    timeout_s=30,
                )
            self._boxes.pop(key, None)
            return rm.exit_code == 0

    async def reap_idle(self) -> int:
        """Stop/remove VMs idle past idle_vm_seconds while preserving workspace volumes."""
        now = time.monotonic()
        removed = 0
        for _key, rec in list(self._boxes.items()):
            if now - rec.last_used >= self._settings.idle_vm_seconds:
                await self.destroy(rec.task_id, rec.kind, remove_volume=False)
                removed += 1
        return removed


def create_manager_app(settings: Settings, *, run_preflight: bool = True) -> FastAPI:
    """Create the sandbox-manager FastAPI application."""
    register_secrets(settings.secret_values())
    controller = RuntimeController(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if run_preflight:
            await kata_preflight(settings)
            await network_preflight(settings)

        async def _reaper_loop() -> None:
            while True:
                await asyncio.sleep(60)
                try:
                    await controller.reap_idle()
                except Exception:
                    logger.exception("Idle VM reaper error")

        reaper = asyncio.create_task(_reaper_loop())
        try:
            yield
        finally:
            reaper.cancel()

    app = FastAPI(title="mobius-sandbox-manager", lifespan=lifespan)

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
    async def box_ensure(task_id: UUID, kind: BoxKind) -> dict[str, str]:
        try:
            return await controller.ensure(task_id, kind)
        except SandboxError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post(
        "/box/{task_id}/{kind}/exec",
        response_model=ExecResponse,
        dependencies=[Depends(_verify_token)],
    )
    async def box_exec(task_id: UUID, kind: BoxKind, body: ExecRequest) -> ExecResponse:
        try:
            return await controller.exec_cmd(task_id, kind, body)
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
        removed = await controller.destroy(task_id, kind, remove_volume=remove_volume)
        return DeleteResponse(removed=removed)

    return app


def main() -> None:
    configure_logging()
    settings = Settings(
        database_url=os.environ.get("MOBIUS_DATABASE_URL", "unused://"),
    )
    app = create_manager_app(settings, run_preflight=True)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8080,
        ssl_certfile=settings.sandbox_tls_cert or None,
        ssl_keyfile=settings.sandbox_tls_key or None,
    )


if __name__ == "__main__":
    main()
