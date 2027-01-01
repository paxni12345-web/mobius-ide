"""Sandbox HTTP client talking to sandbox-manager (no Docker socket in worker/api)."""

from __future__ import annotations

import base64
import posixpath
from dataclasses import dataclass
from uuid import UUID

import httpx

from mobius.errors import SandboxError, ToolInputError

WORKSPACE_ROOT = "/workspace"


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool


def resolve_workspace_path(path: str) -> str:
    """Lexically normalize path and confine it strictly under /workspace."""
    if "\x00" in path:
        raise ToolInputError("Path must not contain null bytes")
    raw = path.strip() or "."
    if raw.startswith("/"):
        normalized = posixpath.normpath(raw)
    else:
        normalized = posixpath.normpath(posixpath.join(WORKSPACE_ROOT, raw))
    if normalized != WORKSPACE_ROOT and not normalized.startswith(WORKSPACE_ROOT + "/"):
        raise ToolInputError(f"Path escapes /workspace: {path}")
    return normalized


class Sandbox:
    """Per-task sandbox client delegating container lifecycle & exec to sandbox-manager."""

    def __init__(
        self,
        task_id: UUID,
        image: str,
        *,
        manager_url: str = "http://sandbox-manager:8080",
        token: str = "",
        http: httpx.AsyncClient | None = None,
        user_id: UUID | None = None,
    ) -> None:
        self.task_id = task_id
        self.image = image
        self.name = f"mobius-{task_id}"
        self._manager_url = manager_url.rstrip("/")
        self._token = token
        self._http = http
        self._owns_client = http is None
        self._user_id = str(user_id) if user_id is not None else ""

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=660.0)
        return self._http

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token}"}
        if self._user_id:
            headers["X-Mobius-User-Id"] = self._user_id
        return headers

    def resolve(self, path: str) -> str:
        """Normalize path and verify it stays inside /workspace."""
        return resolve_workspace_path(path)

    async def ensure(self) -> None:
        url = f"{self._manager_url}/box/{self.task_id}/sandbox/ensure"
        try:
            resp = await self._client().post(url, headers=self._headers())
        except httpx.HTTPError as exc:
            raise SandboxError(f"Sandbox manager unreachable: {exc}") from exc
        if resp.status_code >= 400:
            raise SandboxError(f"Sandbox ensure failed ({resp.status_code}): {resp.text[:300]}")

    async def exec(
        self,
        argv: list[str],
        timeout_s: int = 120,
        stdin: bytes | None = None,
    ) -> ExecResult:
        url = f"{self._manager_url}/box/{self.task_id}/sandbox/exec"
        payload: dict[str, object] = {
            "argv": argv,
            "timeout_s": max(1, min(int(timeout_s), 600)),
        }
        if stdin is not None:
            payload["stdin_b64"] = base64.b64encode(stdin).decode("ascii")
        try:
            resp = await self._client().post(url, json=payload, headers=self._headers())
        except httpx.HTTPError as exc:
            raise SandboxError(f"Sandbox exec failed: {exc}") from exc
        if resp.status_code >= 400:
            raise SandboxError(f"Sandbox exec error ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        return ExecResult(
            exit_code=int(data["exit_code"]),
            stdout=str(data.get("stdout", "")),
            stderr=str(data.get("stderr", "")),
            timed_out=bool(data.get("timed_out", False)),
        )

    async def resolve_realpath(self, path: str) -> str:
        """Resolve symlinks inside the sandbox and verify the real target stays under /workspace."""
        target = self.resolve(path)
        res = await self.exec(["realpath", "-m", "--", target], timeout_s=10)
        if res.exit_code != 0 or res.timed_out:
            raise SandboxError(f"Failed to resolve path inside sandbox: {res.stderr.strip()}")
        resolved = res.stdout.strip()
        if not resolved or "\n" in resolved:
            raise ToolInputError(f"Invalid resolved path inside sandbox: {path}")
        if resolved != WORKSPACE_ROOT and not resolved.startswith(WORKSPACE_ROOT + "/"):
            raise ToolInputError(f"Symlink escapes /workspace: {path}")
        return resolved

    async def _realpath_checked(self, path: str) -> str:
        return await self.resolve_realpath(path)

    async def read_file(self, path: str) -> bytes:
        real = await self._realpath_checked(path)
        py = (
            "import base64, pathlib, sys\n"
            "p = pathlib.Path(sys.argv[1])\n"
            "if not p.is_file():\n"
            "  print('not a file', file=sys.stderr); sys.exit(2)\n"
            "sys.stdout.write(base64.b64encode(p.read_bytes()).decode('ascii'))\n"
        )
        res = await self.exec(["python3", "-c", py, real], timeout_s=30)
        if res.exit_code != 0:
            raise SandboxError(f"read_file failed for {path}: {res.stderr.strip()}")
        try:
            return base64.b64decode(res.stdout)
        except ValueError as exc:
            raise SandboxError(f"Invalid base64 payload reading {path}") from exc

    async def write_file(self, path: str, data: bytes) -> None:
        real = await self._realpath_checked(path)
        py = (
            "import os, pathlib, sys, tempfile\n"
            "target = pathlib.Path(sys.argv[1])\n"
            "target.parent.mkdir(parents=True, exist_ok=True)\n"
            "payload = sys.stdin.buffer.read()\n"
            "fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix='.mobius-tmp-')\n"
            "try:\n"
            "  with os.fdopen(fd, 'wb') as f:\n"
            "    f.write(payload)\n"
            "    f.flush()\n"
            "    os.fsync(f.fileno())\n"
            "  os.replace(tmp_name, target)\n"
            "except Exception:\n"
            "  try: os.unlink(tmp_name)\n"
            "  except OSError: pass\n"
            "  raise\n"
        )
        res = await self.exec(["python3", "-c", py, real], timeout_s=30, stdin=data)
        if res.exit_code != 0:
            raise SandboxError(f"write_file failed for {path}: {res.stderr.strip()}")

    async def destroy(self, remove_volume: bool = False) -> None:
        url = f"{self._manager_url}/box/{self.task_id}/sandbox"
        try:
            resp = await self._client().delete(
                url,
                params={"remove_volume": str(remove_volume).lower()},
                headers=self._headers(),
            )
            if resp.status_code >= 400:
                raise SandboxError(
                    f"Sandbox destroy failed ({resp.status_code}): {resp.text[:300]}"
                )
        except httpx.HTTPError as exc:
            raise SandboxError(f"Sandbox destroy unreachable: {exc}") from exc
        finally:
            if self._owns_client and self._http is not None:
                await self._http.aclose()
                self._http = None
