"""All /v1 API routes, Stripe webhooks, and admin endpoints (specs 08, 15, 17, 18, 19, 21)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlparse
from uuid import UUID

import asyncpg
import stripe
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from mobius.api.auth import SESSION_COOKIE, current_user, require_admin
from mobius.api.limits import RateLimiter, check_concurrent_tasks
from mobius.browser.client import BrowserClient
from mobius.config import Settings
from mobius.errors import Conflict, Forbidden, NotFound, RateLimited, SandboxError, ToolInputError
from mobius.sandbox.docker import Sandbox
from mobius.store import admin as admin_store
from mobius.store import artifacts as artifacts_store
from mobius.store import billing as billing_store
from mobius.store import events as events_store
from mobius.store import memory as memory_store
from mobius.store import tasks as tasks_store
from mobius.store import users as users_store
from mobius.store.db import user_tx
from mobius.types import Artifact, LedgerEntry, Memory, Task, TaskStatus, User

logger = logging.getLogger(__name__)

MAX_FILE_READ_BYTES = 2 * 1024 * 1024  # 2 MB per spec 15
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB per spec 15

router = APIRouter()


class CreateTaskBody(BaseModel):
    goal: str = Field(min_length=1, max_length=20000)


class MessageBody(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


class ApprovalBody(BaseModel):
    approved: bool
    reason: str = ""


class WriteFileBody(BaseModel):
    path: str = Field(min_length=1)
    content: str
    base_sha256: str


class BrowserInputBody(BaseModel):
    type: Literal["click", "text", "key"]
    x: float | None = None
    y: float | None = None
    text: str | None = None
    key: str | None = None


class CheckoutBody(BaseModel):
    pack: str = Field(min_length=1)


class KillSwitchBody(BaseModel):
    enabled: bool


def _settings(request: Request) -> Settings:
    s: Settings = request.app.state.settings
    return s


def _api_pool(request: Request) -> asyncpg.Pool:
    p: asyncpg.Pool = request.app.state.api_pool
    return p


def _admin_pool(request: Request) -> asyncpg.Pool:
    p: asyncpg.Pool = request.app.state.admin_pool
    return p


def _webhook_pool(request: Request) -> asyncpg.Pool | None:
    p: asyncpg.Pool | None = getattr(request.app.state, "webhook_pool", None)
    return p


def _limiter(request: Request) -> RateLimiter:
    rl: RateLimiter = request.app.state.rate_limiter
    return rl


def _blob_store(request: Request) -> artifacts_store.BlobStore:
    store: artifacts_store.BlobStore | None = getattr(request.app.state, "blob_store", None)
    if store is not None:
        return store
    return artifacts_store.build_blob_store(
        _settings(request),
        client=getattr(request.app.state, "http", None),
    )


def _sandbox_for(request: Request, task_id: UUID, *, user_id: UUID | None = None) -> Sandbox:
    factory = getattr(request.app.state, "sandbox_factory", None)
    if factory is not None:
        sb: Sandbox = factory(task_id)
        return sb
    s = _settings(request)
    sandbox_http = getattr(request.app.state, "sandbox_http", None) or request.app.state.http
    return Sandbox(
        task_id,
        s.sandbox_image,
        manager_url=s.sandbox_manager_url,
        token=s.sandbox_token.get_secret_value(),
        http=sandbox_http,
        user_id=user_id,
    )


def _browser_for(request: Request, task_id: UUID, *, user_id: UUID | None = None) -> BrowserClient:
    factory = getattr(request.app.state, "browser_factory", None)
    if factory is not None:
        br: BrowserClient = factory(task_id)
        return br
    s = _settings(request)
    sandbox_http = getattr(request.app.state, "sandbox_http", None) or request.app.state.http
    return BrowserClient(
        task_id,
        manager_url=s.sandbox_manager_url,
        token=s.sandbox_token.get_secret_value(),
        http=sandbox_http,
        trusted_domains=s.browser_trusted_domains,
        user_id=user_id,
    )


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, NotFound):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, Conflict):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, RateLimited):
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    if isinstance(exc, Forbidden):
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if isinstance(exc, ToolInputError):
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if isinstance(exc, SandboxError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    raise exc


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


# --- Tasks ---


@router.post("/v1/tasks", response_model=Task, status_code=201)
async def create_task(
    body: CreateTaskBody,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> Task:
    settings = _settings(request)
    try:
        _limiter(request).check(user.id)
        async with user_tx(_api_pool(request), user.id) as conn:
            await check_concurrent_tasks(conn, user.id, settings.max_concurrent_tasks_per_user)
            return await tasks_store.create(
                conn,
                user.id,
                body.goal,
                token_budget=settings.max_total_tokens,
            )
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.get("/v1/tasks", response_model=list[Task])
async def list_tasks(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(current_user),  # noqa: B008
) -> list[Task]:
    async with user_tx(_api_pool(request), user.id) as conn:
        return await tasks_store.list_main(conn, user.id, limit=limit)


@router.get("/v1/tasks/{task_id}", response_model=Task)
async def get_task(
    task_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> Task:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            return await tasks_store.get(conn, task_id, user_id=user.id)
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.get("/v1/tasks/{task_id}/events")
async def stream_events(
    task_id: UUID,
    request: Request,
    after: int = Query(default=0, ge=0),
    user: User = Depends(current_user),  # noqa: B008
) -> StreamingResponse:
    # Verify task ownership BEFORE opening SSE stream (cross-user -> 404).
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.get(conn, task_id, user_id=user.id)
    except Exception as exc:
        _raise_http(exc)

    last_event_id = request.headers.get("last-event-id")
    cursor = after
    if last_event_id and last_event_id.isdigit():
        cursor = max(cursor, int(last_event_id))

    notifier = request.app.state.notifier
    api_pool = _api_pool(request)

    async def _event_gen() -> AsyncIterator[str]:
        nonlocal cursor
        wake = notifier.subscribe(task_id)
        try:
            last_ping = asyncio.get_running_loop().time()
            while True:
                if await request.is_disconnected():
                    break
                async with user_tx(api_pool, user.id) as conn:
                    batch = await events_store.list_after(conn, task_id, after=cursor, limit=500)
                if batch:
                    for ev in batch:
                        cursor = ev.seq
                        data = json.dumps(ev.model_dump(mode="json"), ensure_ascii=False)
                        yield f"id: {ev.seq}\ndata: {data}\n\n"
                    last_ping = asyncio.get_running_loop().time()
                    continue

                wake.clear()
                # Double-check after clearing to close the subscribe/notify race window.
                async with user_tx(api_pool, user.id) as conn:
                    retry_batch = await events_store.list_after(
                        conn, task_id, after=cursor, limit=500
                    )
                if retry_batch:
                    for ev in retry_batch:
                        cursor = ev.seq
                        data = json.dumps(ev.model_dump(mode="json"), ensure_ascii=False)
                        yield f"id: {ev.seq}\ndata: {data}\n\n"
                    last_ping = asyncio.get_running_loop().time()
                    continue

                try:
                    await asyncio.wait_for(wake.wait(), timeout=10.0)
                except TimeoutError:
                    pass

                now = asyncio.get_running_loop().time()
                if now - last_ping >= 15.0:
                    yield ": ping\n\n"
                    last_ping = now
        finally:
            notifier.unsubscribe(task_id, wake)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/v1/tasks/{task_id}/messages", status_code=202)
async def post_message(
    task_id: UUID,
    body: MessageBody,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, bool]:
    try:
        _limiter(request).check(user.id)
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.post_message(conn, task_id, body.text, user_id=user.id)
        return {"accepted": True}
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.post("/v1/tasks/{task_id}/approvals/{call_id}", status_code=202)
async def decide_approval(
    task_id: UUID,
    call_id: str,
    body: ApprovalBody,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, bool]:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.decide_approval(
                conn,
                task_id,
                call_id,
                body.approved,
                body.reason,
                user_id=user.id,
            )
        return {"accepted": True}
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.post("/v1/tasks/{task_id}/pause", status_code=202)
async def pause_task(
    task_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, bool]:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.pause(conn, task_id, user_id=user.id)
        return {"accepted": True}
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.post("/v1/tasks/{task_id}/resume", status_code=202)
async def resume_task(
    task_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, bool]:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.resume(conn, task_id, user_id=user.id)
        return {"accepted": True}
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.post("/v1/tasks/{task_id}/cancel", status_code=202)
async def cancel_task(
    task_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, bool]:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.cancel_tree(conn, task_id, user_id=user.id)
        return {"accepted": True}
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


# --- Workspace Files & Children ---


@router.get("/v1/tasks/{task_id}/tree")
async def get_tree(
    task_id: UUID,
    request: Request,
    path: str = Query(default="."),
    user: User = Depends(current_user),  # noqa: B008
) -> list[dict[str, Any]]:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.get(conn, task_id, user_id=user.id)
        sandbox = _sandbox_for(request, task_id, user_id=user.id)
        target = await sandbox.resolve_realpath(path)
        py = (
            "import json, os, pathlib, sys\n"
            "ws_real = os.path.realpath('/workspace')\n"
            "root_real = os.path.realpath(sys.argv[1])\n"
            "if root_real != ws_real and not root_real.startswith(ws_real + '/'):\n"
            "  print('path escapes /workspace', file=sys.stderr); sys.exit(3)\n"
            "root = pathlib.Path(root_real)\n"
            "if not root.exists():\n"
            "  print('[]'); sys.exit(0)\n"
            "entries = []\n"
            "for entry in sorted(root.iterdir(), key=lambda p: (p.name)):\n"
            "  if entry.name in {'.git', 'node_modules'}:\n"
            "    continue\n"
            "  entry_real = os.path.realpath(str(entry))\n"
            "  if entry_real != ws_real and not entry_real.startswith(ws_real + '/'):\n"
            "    continue\n"
            "  try:\n"
            "    st = os.stat(entry_real)\n"
            "  except OSError:\n"
            "    continue\n"
            "  is_dir = os.path.isdir(entry_real)\n"
            "  rel = os.path.relpath(str(entry), '/workspace')\n"
            "  entries.append({'path': rel, 'type': 'dir' if is_dir else 'file',"
            " 'size': st.st_size})\n"
            "entries.sort(key=lambda e: (e['type'] != 'dir', e['path']))\n"
            "print(json.dumps(entries))\n"
        )
        res = await sandbox.exec(["python3", "-c", py, target], timeout_s=20)
        if res.exit_code == 3:
            raise ToolInputError(res.stderr.strip() or f"Path escapes /workspace: {path}")
        if res.exit_code != 0:
            raise SandboxError(res.stderr.strip() or "tree failed")
        data = json.loads(res.stdout or "[]")
        return list(data)
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.get("/v1/tasks/{task_id}/file")
async def read_workspace_file(
    task_id: UUID,
    request: Request,
    path: str = Query(min_length=1),
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, str]:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.get(conn, task_id, user_id=user.id)
        sandbox = _sandbox_for(request, task_id, user_id=user.id)
        data = await sandbox.read_file(path)
        if len(data) > MAX_FILE_READ_BYTES:
            raise ToolInputError("File exceeds 2 MB limit for IDE editor")
        if b"\x00" in data[:8192]:
            raise ToolInputError("Cannot open binary file in text editor")
        digest = hashlib.sha256(data).hexdigest()
        return {"content": data.decode("utf-8", errors="replace"), "sha256": digest}
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.put("/v1/tasks/{task_id}/file")
async def write_workspace_file(
    task_id: UUID,
    body: WriteFileBody,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, str]:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            task = await tasks_store.get(conn, task_id, user_id=user.id)
            if task.status == TaskStatus.RUNNING:
                raise Conflict("Cannot save file while task is RUNNING")

        sandbox = _sandbox_for(request, task_id, user_id=user.id)
        existing_bytes = await sandbox.read_file(body.path)
        current_sha = hashlib.sha256(existing_bytes).hexdigest()
        if current_sha != body.base_sha256:
            raise Conflict("File was modified since you opened it (sha256 mismatch)")

        new_bytes = body.content.encode("utf-8")
        if len(new_bytes) > MAX_FILE_READ_BYTES:
            raise ToolInputError("File exceeds 2 MB limit")
        await sandbox.write_file(body.path, new_bytes)
        new_sha = hashlib.sha256(new_bytes).hexdigest()

        async with user_tx(_api_pool(request), user.id) as conn:
            await events_store.append(
                conn,
                task_id,
                "system_note",
                {"text": f"ผู้ใช้แก้ {body.path}"},
            )
        return {"sha256": new_sha}
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.post("/v1/tasks/{task_id}/files", status_code=201)
async def upload_workspace_file(
    task_id: UUID,
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, Any]:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.get(conn, task_id, user_id=user.id)

        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ToolInputError("Upload exceeds 20 MB limit")
        safe_name = Path(file.filename or "upload.bin").name
        if not safe_name or safe_name in {".", ".."}:
            raise ToolInputError("Invalid upload filename")

        sandbox = _sandbox_for(request, task_id, user_id=user.id)
        dest = f"/workspace/uploads/{safe_name}"
        await sandbox.write_file(dest, data)
        return {"path": dest, "name": safe_name, "size": len(data)}
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.get("/v1/tasks/{task_id}/artifacts", response_model=list[Artifact])
async def list_artifacts(
    task_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> list[Artifact]:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.get(conn, task_id, user_id=user.id)
            return await artifacts_store.list_for_task(conn, task_id, user_id=user.id)
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


def _safe_content_disposition(filename: str) -> str:
    clean = filename.replace("\r", "").replace("\n", "").replace('"', "_")
    ascii_fallback = clean.encode("ascii", "ignore").decode("ascii").strip() or "artifact"
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(clean)}"


@router.get("/v1/artifacts/{artifact_id}/download")
async def download_artifact(
    artifact_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> Response:
    settings = _settings(request)
    if settings.artifact_origin:
        expected_host = urlparse(settings.artifact_origin).netloc.lower()
        req_host = request.headers.get("host", "").lower()
        if expected_host and req_host != expected_host:
            target = f"{settings.artifact_origin.rstrip('/')}{request.url.path}"
            return RedirectResponse(url=target, status_code=307)

    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            art = await artifacts_store.get(conn, artifact_id, user_id=user.id)
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc

    try:
        raw = await _blob_store(request).get(artifacts_store.artifact_key(art.id))
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="Artifact file missing") from exc
    return Response(
        content=raw,
        media_type=art.mime,
        headers={
            "Content-Disposition": _safe_content_disposition(art.name),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
    )


@router.get("/v1/tasks/{task_id}/screen")
async def get_screen(
    task_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> Response:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.get(conn, task_id, user_id=user.id)
    except Exception as exc:
        _raise_http(exc)
    try:
        raw = await _blob_store(request).get(artifacts_store.screen_key(task_id))
    except NotFound as exc:
        legacy_path = _settings(request).data_dir / str(task_id) / "screen.jpg"
        if not await asyncio.to_thread(legacy_path.is_file):
            raise HTTPException(status_code=404, detail="No browser screenshot available") from exc
        raw = await asyncio.to_thread(legacy_path.read_bytes)
    return Response(
        content=raw,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/v1/tasks/{task_id}/children", response_model=list[Task])
async def list_children(
    task_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> list[Task]:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await tasks_store.get(conn, task_id, user_id=user.id)
            return await tasks_store.list_children(conn, task_id, user_id=user.id)
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


# --- Browser Takeover (spec 17) ---


@router.post("/v1/tasks/{task_id}/takeover", response_model=Task)
async def start_takeover(
    task_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> Task:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            return await tasks_store.set_takeover(conn, task_id, True, user_id=user.id)
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.post("/v1/tasks/{task_id}/browser/input")
async def browser_input(
    task_id: UUID,
    body: BrowserInputBody,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, bool]:
    # Never log or persist typed text/keys (spec 17).
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            task = await tasks_store.get(conn, task_id, user_id=user.id)
            if not task.takeover:
                raise Conflict("Takeover must be active to send browser input")
        browser = _browser_for(request, task_id, user_id=user.id)
        res = await browser.call("input", body.model_dump(exclude_none=True), allow_write=True)
        if "error" in res:
            raise SandboxError(str(res["error"]))
        try:
            jpeg = await browser.screenshot()
            await _blob_store(request).put(
                artifacts_store.screen_key(task_id),
                jpeg,
                content_type="image/jpeg",
            )
        except SandboxError:
            pass
        return {"ok": True}
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.post("/v1/tasks/{task_id}/release", response_model=Task)
async def release_takeover(
    task_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> Task:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            return await tasks_store.set_takeover(conn, task_id, False, user_id=user.id)
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


# --- Memories (spec 17) ---


@router.get("/v1/memories", response_model=list[Memory])
async def get_memories(
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> list[Memory]:
    async with user_tx(_api_pool(request), user.id) as conn:
        return await memory_store.list_memories(conn, user.id)


@router.delete("/v1/memories/{memory_id}", status_code=204)
async def delete_memory(
    memory_id: UUID,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> Response:
    try:
        async with user_tx(_api_pool(request), user.id) as conn:
            await memory_store.delete(conn, user.id, memory_id)
        return Response(status_code=204)
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


# --- Account & PDPA Export/Deletion (spec 21) ---


@router.get("/v1/me")
async def get_me(
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, Any]:
    async with user_tx(_api_pool(request), user.id) as conn:
        balance = await billing_store.get_balance(conn, user.id)
    return {
        "id": str(user.id),
        "email": user.email,
        "role": user.role,
        "credits": balance,
        "created_at": user.created_at.isoformat(),
    }


@router.get("/v1/me/export")
async def export_me(
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, Any]:
    async with user_tx(_api_pool(request), user.id) as conn:
        return await users_store.export_user_data(conn, user)


@router.delete("/v1/me")
async def delete_me(
    request: Request,
    response: Response,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, bool]:
    raw_token = request.cookies.get(SESSION_COOKIE)
    if not raw_token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    async def _destroy_task_resources(tid: UUID) -> None:
        await _sandbox_for(request, tid, user_id=user.id).destroy(remove_volume=True)
        await _browser_for(request, tid, user_id=user.id).destroy()

    try:
        await users_store.delete_account(
            _api_pool(request),
            _settings(request).data_dir,
            user.id,
            session_token_hash=users_store.hash_session_token(raw_token),
            blob_store=_blob_store(request),
            destroy_task_resources=_destroy_task_resources,
        )
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc
    response.delete_cookie(SESSION_COOKIE)
    return {"deleted": True}


# --- Billing & Stripe (spec 19) ---


@router.get("/v1/billing/balance")
async def get_balance(
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, int]:
    async with user_tx(_api_pool(request), user.id) as conn:
        credits = await billing_store.get_balance(conn, user.id)
    return {"credits": credits}


@router.get("/v1/billing/ledger", response_model=list[LedgerEntry])
async def get_ledger(
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> list[LedgerEntry]:
    async with user_tx(_api_pool(request), user.id) as conn:
        return await billing_store.list_ledger(conn, user.id)


@router.post("/v1/billing/checkout")
async def create_checkout(
    body: CheckoutBody,
    request: Request,
    user: User = Depends(current_user),  # noqa: B008
) -> dict[str, str]:
    settings = _settings(request)
    if body.pack not in settings.credit_packs:
        raise HTTPException(status_code=422, detail=f"Unknown credit pack: {body.pack}")
    secret_key = settings.stripe_secret_key.get_secret_value()
    if not secret_key:
        raise HTTPException(status_code=503, detail="Stripe billing is not configured")

    credits = settings.credit_packs[body.pack]
    public = settings.public_url.rstrip("/")

    def _create_session() -> str:
        stripe.api_key = secret_key
        session = stripe.checkout.Session.create(
            mode="payment",
            line_items=[{"price": body.pack, "quantity": 1}],
            success_url=f"{public}/?checkout=success",
            cancel_url=f"{public}/?checkout=cancel",
            client_reference_id=str(user.id),
            metadata={"user_id": str(user.id), "pack": body.pack, "credits": str(credits)},
        )
        return str(session.url)

    url = await asyncio.to_thread(_create_session)
    return {"url": url}


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request) -> dict[str, Any]:
    settings = _settings(request)
    wh_secret = settings.stripe_webhook_secret.get_secret_value()
    if not wh_secret:
        raise HTTPException(status_code=503, detail="Stripe webhook secret not configured")

    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")
    try:
        event = stripe.Webhook.construct_event(payload, sig, wh_secret)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid Stripe signature: {exc}") from exc

    event_dict: dict[str, Any] = (
        event.to_dict_recursive()
        if hasattr(event, "to_dict_recursive")
        else (event.to_dict() if hasattr(event, "to_dict") else dict(event))
    )
    etype = str(event_dict.get("type", ""))
    data_obj = event_dict.get("data", {}).get("object", {})
    pool = _webhook_pool(request)
    if pool is None:
        raise HTTPException(
            status_code=503,
            detail="Stripe webhook database role not configured",
        )
    applied = False

    if etype in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
        if data_obj.get("payment_status") == "paid":
            meta = data_obj.get("metadata") or {}
            raw_uid = meta.get("user_id") or data_obj.get("client_reference_id")
            pack = str(meta.get("pack", ""))
            session_id = str(data_obj.get("id", ""))
            credits = settings.credit_packs.get(pack, 0)
            if raw_uid and session_id and credits > 0:
                applied = await billing_store.apply_stripe_credit(
                    pool,
                    UUID(str(raw_uid)),
                    credits,
                    session_id,
                )
    elif etype in {"charge.refunded", "charge.dispute.created"}:
        meta = data_obj.get("metadata") or {}
        raw_uid = meta.get("user_id")
        credits = int(meta.get("credits", 0))
        event_id = str(event_dict.get("id", ""))
        if raw_uid and event_id and credits > 0:
            applied = await billing_store.apply_stripe_refund_or_dispute(
                pool,
                UUID(str(raw_uid)),
                credits,
                event_id,
            )

    return {"received": True, "applied": applied}


# --- Admin (spec 21) ---


@router.post("/v1/admin/users/{target_user_id}/suspend")
async def admin_suspend_user(
    target_user_id: UUID,
    request: Request,
    admin: User = Depends(require_admin),  # noqa: B008
) -> dict[str, bool]:
    try:
        await admin_store.suspend_user(_admin_pool(request), str(admin.id), target_user_id)
        return {"suspended": True}
    except Exception as exc:
        _raise_http(exc)
        raise AssertionError("unreachable") from exc


@router.post("/v1/admin/kill-switch")
async def admin_kill_switch(
    body: KillSwitchBody,
    request: Request,
    admin: User = Depends(require_admin),  # noqa: B008
) -> dict[str, bool]:
    await admin_store.set_flag(
        _admin_pool(request),
        "kill_switch",
        "true" if body.enabled else "false",
        str(admin.id),
    )
    return {"kill_switch": body.enabled}


@router.get("/v1/admin/audit")
async def admin_audit_log(
    request: Request,
    limit: int = Query(default=200, ge=1, le=500),
    _admin: User = Depends(require_admin),  # noqa: B008
) -> list[dict[str, Any]]:
    return await admin_store.list_audit(_admin_pool(request), limit=limit)
