"""BrowserClient calling browser container via sandbox-manager HTTP API (no exposed ports)."""

from __future__ import annotations

import base64
import json
from typing import Any
from uuid import UUID

import httpx

from mobius.errors import SandboxError


class BrowserClient:
    """Controls the per-task mobius-br-{task_id} container through sandbox-manager."""

    def __init__(
        self,
        task_id: UUID,
        *,
        manager_url: str = "http://sandbox-manager:8080",
        token: str = "",
        http: httpx.AsyncClient | None = None,
        trusted_domains: list[str] | None = None,
        user_id: UUID | None = None,
    ) -> None:
        self.task_id = task_id
        self.name = f"mobius-br-{task_id}"
        self._manager_url = manager_url.rstrip("/")
        self._token = token
        self._http = http
        self._owns_client = http is None
        self._trusted_domains = list(trusted_domains or [])
        self._user_id = str(user_id) if user_id is not None else ""

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=120.0)
        return self._http

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token}"}
        if self._user_id:
            headers["X-Mobius-User-Id"] = self._user_id
        return headers

    async def ensure(self) -> None:
        url = f"{self._manager_url}/box/{self.task_id}/browser/ensure"
        try:
            resp = await self._client().post(url, headers=self._headers())
        except httpx.HTTPError as exc:
            raise SandboxError(f"Browser manager unreachable: {exc}") from exc
        if resp.status_code >= 400:
            raise SandboxError(f"Browser ensure failed ({resp.status_code}): {resp.text[:300]}")

    async def call(
        self,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        allow_write: bool = False,
    ) -> dict[str, Any]:
        await self.ensure()
        cmd_payload = json.dumps(
            {
                "action": action,
                "args": args or {},
                "allow_write": allow_write,
                "trusted_domains": self._trusted_domains,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        url = f"{self._manager_url}/box/{self.task_id}/browser/exec"
        req_body = {
            "argv": ["python3", "/opt/browser/ctl.py"],
            "timeout_s": 60,
            "stdin_b64": base64.b64encode(cmd_payload).decode("ascii"),
        }
        try:
            resp = await self._client().post(url, json=req_body, headers=self._headers())
        except httpx.HTTPError as exc:
            raise SandboxError(f"Browser exec failed: {exc}") from exc
        if resp.status_code >= 400:
            raise SandboxError(f"Browser exec error ({resp.status_code}): {resp.text[:300]}")
        exec_data = resp.json()
        if int(exec_data.get("exit_code", 1)) != 0:
            raise SandboxError(f"Browser ctl failed: {exec_data.get('stderr', '')[:300]}")
        try:
            result = json.loads(str(exec_data.get("stdout", "{}")))
        except ValueError as exc:
            raise SandboxError(f"Invalid browser ctl response: {exc}") from exc
        if not isinstance(result, dict):
            raise SandboxError("Browser ctl returned non-object JSON")
        return result

    async def screenshot(self) -> bytes:
        res = await self.call("screenshot")
        b64 = res.get("jpeg_b64")
        if not isinstance(b64, str):
            raise SandboxError(str(res.get("error", "Screenshot failed")))
        return base64.b64decode(b64)

    async def destroy(self) -> None:
        url = f"{self._manager_url}/box/{self.task_id}/browser"
        try:
            resp = await self._client().delete(url, headers=self._headers())
            if resp.status_code >= 400:
                raise SandboxError(
                    f"Browser destroy failed ({resp.status_code}): {resp.text[:300]}"
                )
        except httpx.HTTPError as exc:
            raise SandboxError(f"Browser destroy unreachable: {exc}") from exc
        finally:
            if self._owns_client and self._http is not None:
                await self._http.aclose()
                self._http = None
