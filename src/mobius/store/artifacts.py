"""Artifact storage on disk (named by UUID) and metadata in PostgreSQL."""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg

from mobius.errors import NotFound, ToolInputError
from mobius.store.db import PoolOrConn, acquire_conn
from mobius.types import Artifact

MAX_ARTIFACT_BYTES = 50 * 1024 * 1024  # 50 MB per spec 13


def _guess_mime(name: str) -> str:
    lower = name.lower()
    if lower.endswith(".docx"):
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if lower.endswith(".pptx"):
        return "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    if lower.endswith(".xlsx"):
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if lower.endswith(".pdf"):
        return "application/pdf"
    if lower.endswith(".md"):
        return "text/markdown; charset=utf-8"
    if lower.endswith(".html") or lower.endswith(".htm"):
        return "text/html; charset=utf-8"
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


def _write_bytes_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(target)


def _record_to_artifact(row: asyncpg.Record) -> Artifact:
    return Artifact(
        id=row["id"],
        task_id=row["task_id"],
        name=str(row["name"]),
        mime=str(row["mime"]),
        size=int(row["size"]),
        sha256=str(row["sha256"]),
        created_at=row["created_at"],
    )


def open_path(data_dir: Path, artifact: Artifact) -> Path:
    """Return on-disk path keyed strictly by artifact UUID (never model filename)."""
    return data_dir / "artifacts" / str(artifact.id)


async def save(
    pool: PoolOrConn,
    data_dir: Path,
    task_id: UUID,
    name: str,
    data: bytes,
    *,
    mime: str | None = None,
) -> Artifact:
    """Persist artifact bytes to disk and metadata to DB (<= 50 MB)."""
    if len(data) > MAX_ARTIFACT_BYTES:
        raise ToolInputError(f"Artifact exceeds maximum size of {MAX_ARTIFACT_BYTES} bytes")
    clean_name = Path(name).name.strip()
    if not clean_name:
        raise ToolInputError("Artifact name must not be empty")

    artifact_id = uuid4()
    digest = hashlib.sha256(data).hexdigest()
    content_type = mime or _guess_mime(clean_name)
    dest = data_dir / "artifacts" / str(artifact_id)
    await asyncio.to_thread(_write_bytes_atomic, dest, data)

    try:
        async with acquire_conn(pool) as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO artifacts (id, task_id, name, mime, size, sha256)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING id, task_id, name, mime, size, sha256, created_at
                """,
                artifact_id,
                task_id,
                clean_name,
                content_type,
                len(data),
                digest,
            )
    except Exception:
        await asyncio.to_thread(dest.unlink, True)
        raise

    assert row is not None
    return _record_to_artifact(row)


async def list_for_task(
    pool: PoolOrConn,
    task_id: UUID,
    *,
    user_id: UUID | None = None,
) -> list[Artifact]:
    """List artifacts for a task, optionally verifying owning user."""
    async with acquire_conn(pool) as conn:
        if user_id is not None:
            rows = await conn.fetch(
                """
                SELECT a.id, a.task_id, a.name, a.mime, a.size, a.sha256, a.created_at
                FROM artifacts a
                JOIN tasks t ON t.id = a.task_id
                WHERE a.task_id = $1 AND t.user_id = $2
                ORDER BY a.created_at ASC
                """,
                task_id,
                user_id,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT id, task_id, name, mime, size, sha256, created_at
                FROM artifacts
                WHERE task_id = $1
                ORDER BY created_at ASC
                """,
                task_id,
            )
    return [_record_to_artifact(r) for r in rows]


async def get(
    pool: PoolOrConn,
    artifact_id: UUID,
    *,
    user_id: UUID | None = None,
) -> Artifact:
    """Fetch artifact metadata by ID, optionally enforcing ownership."""
    async with acquire_conn(pool) as conn:
        if user_id is not None:
            row = await conn.fetchrow(
                """
                SELECT a.id, a.task_id, a.name, a.mime, a.size, a.sha256, a.created_at
                FROM artifacts a
                JOIN tasks t ON t.id = a.task_id
                WHERE a.id = $1 AND t.user_id = $2
                """,
                artifact_id,
                user_id,
            )
        else:
            row = await conn.fetchrow(
                """
                SELECT id, task_id, name, mime, size, sha256, created_at
                FROM artifacts
                WHERE id = $1
                """,
                artifact_id,
            )
    if row is None:
        raise NotFound(f"Artifact {artifact_id} not found")
    return _record_to_artifact(row)
