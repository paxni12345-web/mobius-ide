"""Artifact storage via BlobStore (local disk or S3-compatible) and metadata in PostgreSQL."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import mimetypes
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote, urlparse
from uuid import UUID, uuid4

import asyncpg
import httpx

from mobius.errors import NotFound, ToolInputError
from mobius.store.db import PoolOrConn, acquire_conn
from mobius.types import Artifact

if TYPE_CHECKING:
    from mobius.config import Settings

MAX_ARTIFACT_BYTES = 50 * 1024 * 1024  # 50 MB per spec 13


class BlobStore(Protocol):
    """Abstract object storage interface for artifacts and screenshots (spec 30)."""

    async def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None: ...

    async def get(self, key: str) -> bytes: ...

    async def delete(self, key: str) -> None: ...

    async def exists(self, key: str) -> bool: ...


def _validate_blob_key(key: str) -> str:
    if not key or "\x00" in key or key.startswith("/") or "\\" in key:
        raise ToolInputError(f"Invalid blob key: {key!r}")
    parts = key.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        raise ToolInputError(f"Invalid blob key: {key!r}")
    return key


def artifact_key(artifact_id: UUID) -> str:
    """Return canonical blob key for an artifact UUID."""
    return f"artifacts/{artifact_id}"


def screen_key(task_id: UUID) -> str:
    """Return canonical blob key for a task browser screenshot."""
    return f"screens/{task_id}/screen.jpg"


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


class LocalBlobStore:
    """Filesystem-backed BlobStore confined strictly under root."""

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    def _resolve(self, key: str) -> Path:
        clean = _validate_blob_key(key)
        target = (self._root / clean).resolve()
        try:
            target.relative_to(self._root)
        except ValueError as exc:
            raise ToolInputError(f"Blob key escapes root: {key!r}") from exc
        return target

    async def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        _ = content_type
        target = self._resolve(key)
        await asyncio.to_thread(_write_bytes_atomic, target, data)

    async def get(self, key: str) -> bytes:
        target = self._resolve(key)
        if not await asyncio.to_thread(target.is_file):
            raise NotFound(f"Blob {key} not found")
        return await asyncio.to_thread(target.read_bytes)

    async def delete(self, key: str) -> None:
        target = self._resolve(key)
        await asyncio.to_thread(target.unlink, True)

    async def exists(self, key: str) -> bool:
        target = self._resolve(key)
        return await asyncio.to_thread(target.is_file)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_headers(
    method: str,
    endpoint: str,
    bucket: str,
    key: str,
    payload: bytes,
    *,
    access_key: str,
    secret_key: str,
    region: str,
    content_type: str | None = None,
    now: datetime | None = None,
) -> tuple[str, dict[str, str]]:
    clean_key = _validate_blob_key(key)
    base = endpoint.rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid S3 endpoint URL: {endpoint!r}")

    base_path = parsed.path.rstrip("/")
    raw_uri = f"{base_path}/{bucket}/{clean_key}"
    canonical_uri = quote(raw_uri, safe="/-_.~")
    url = f"{parsed.scheme}://{parsed.netloc}{canonical_uri}"

    ts = (now or datetime.now(UTC)).astimezone(UTC)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = ts.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()

    headers_lower: dict[str, str] = {
        "host": parsed.netloc,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if content_type is not None:
        headers_lower["content-type"] = content_type

    sorted_keys = sorted(headers_lower.keys())
    canonical_headers = "".join(f"{k}:{headers_lower[k].strip()}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)
    canonical_request = "\n".join(
        [method.upper(), canonical_uri, "", canonical_headers, signed_headers, payload_hash]
    )

    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    k_date = _hmac_sha256(f"AWS4{secret_key}".encode(), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    authorization = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    out_headers = {
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": authorization,
    }
    if content_type is not None:
        out_headers["Content-Type"] = content_type
    return url, out_headers


class S3BlobStore:
    """S3-compatible BlobStore using path-style URLs and AWS SigV4 (no extra SDK dependency)."""

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        *,
        region: str = "us-east-1",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._endpoint = endpoint.rstrip("/")
        self._bucket = bucket.strip("/")
        self._access_key = access_key
        self._secret_key = secret_key
        self._region = region or "us-east-1"
        self._client = client

    async def _request(
        self,
        method: str,
        key: str,
        *,
        data: bytes = b"",
        content_type: str | None = None,
    ) -> httpx.Response:
        url, headers = _sigv4_headers(
            method,
            self._endpoint,
            self._bucket,
            key,
            data,
            access_key=self._access_key,
            secret_key=self._secret_key,
            region=self._region,
            content_type=content_type,
        )
        if self._client is not None:
            return await self._client.request(
                method,
                url,
                headers=headers,
                content=data if method == "PUT" else None,
            )
        async with httpx.AsyncClient(timeout=60.0) as client:
            return await client.request(
                method,
                url,
                headers=headers,
                content=data if method == "PUT" else None,
            )

    async def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        resp = await self._request("PUT", key, data=data, content_type=content_type)
        if resp.status_code >= 400:
            raise RuntimeError(f"S3 PUT {key} failed ({resp.status_code}): {resp.text[:200]}")

    async def get(self, key: str) -> bytes:
        resp = await self._request("GET", key)
        if resp.status_code == 404:
            raise NotFound(f"Blob {key} not found")
        if resp.status_code >= 400:
            raise RuntimeError(f"S3 GET {key} failed ({resp.status_code}): {resp.text[:200]}")
        return resp.content

    async def delete(self, key: str) -> None:
        resp = await self._request("DELETE", key)
        if resp.status_code == 404:
            return
        if resp.status_code >= 400:
            raise RuntimeError(f"S3 DELETE {key} failed ({resp.status_code}): {resp.text[:200]}")

    async def exists(self, key: str) -> bool:
        resp = await self._request("HEAD", key)
        if resp.status_code == 404:
            return False
        if resp.status_code >= 400:
            raise RuntimeError(f"S3 HEAD {key} failed ({resp.status_code}): {resp.text[:200]}")
        return 200 <= resp.status_code < 300


def build_blob_store(
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
) -> BlobStore:
    """Build S3BlobStore when S3 settings are configured, otherwise LocalBlobStore."""
    if settings.s3_endpoint.strip() and settings.s3_bucket.strip():
        return S3BlobStore(
            endpoint=settings.s3_endpoint,
            bucket=settings.s3_bucket,
            access_key=settings.s3_key.get_secret_value(),
            secret_key=settings.s3_secret.get_secret_value(),
            region=settings.s3_region,
            client=client,
        )
    return LocalBlobStore(settings.data_dir)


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
    """Return legacy on-disk path keyed strictly by artifact UUID (never model filename)."""
    return data_dir / "artifacts" / str(artifact.id)


async def save(
    pool: PoolOrConn,
    data_dir: Path,
    task_id: UUID,
    name: str,
    data: bytes,
    *,
    mime: str | None = None,
    blob_store: BlobStore | None = None,
) -> Artifact:
    """Persist artifact bytes to BlobStore and metadata to DB (<= 50 MB)."""
    if len(data) > MAX_ARTIFACT_BYTES:
        raise ToolInputError(f"Artifact exceeds maximum size of {MAX_ARTIFACT_BYTES} bytes")
    clean_name = Path(name).name.strip()
    if not clean_name:
        raise ToolInputError("Artifact name must not be empty")

    artifact_id = uuid4()
    digest = hashlib.sha256(data).hexdigest()
    content_type = mime or _guess_mime(clean_name)
    store: BlobStore = blob_store if blob_store is not None else LocalBlobStore(data_dir)
    key = artifact_key(artifact_id)
    await store.put(key, data, content_type=content_type)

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
        await store.delete(key)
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
