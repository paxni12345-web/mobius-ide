"""Cloud app tests: HTTPS/S3 settings, Local/S3 BlobStore, SigV4, and PWA serving (spec 30)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mobius.api.app import create_app
from mobius.api.auth import SESSION_COOKIE
from mobius.config import validate_settings
from mobius.errors import ConfigError, NotFound, ToolInputError
from mobius.store import artifacts as artifacts_store
from mobius.store import tasks as tasks_store
from mobius.store.artifacts import LocalBlobStore, S3BlobStore, artifact_key
from tests.conftest import create_user_with_session, make_settings


class _FakeS3State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.requests: list[dict[str, str]] = []


def _start_fake_s3() -> tuple[ThreadingHTTPServer, _FakeS3State, str]:
    state = _FakeS3State()

    class Handler(BaseHTTPRequestHandler):
        def _record(self) -> None:
            with state.lock:
                state.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "authorization": self.headers.get("Authorization", ""),
                        "x-amz-date": self.headers.get("x-amz-date", ""),
                        "x-amz-content-sha256": self.headers.get("x-amz-content-sha256", ""),
                    }
                )

        def do_PUT(self) -> None:  # noqa: N802
            self._record()
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            ctype = self.headers.get("Content-Type", "application/octet-stream")
            with state.lock:
                state.objects[self.path] = (body, ctype)
            self.send_response(200)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            self._record()
            with state.lock:
                item = state.objects.get(self.path)
            if item is None:
                self.send_response(404)
                self.end_headers()
                return
            body, ctype = item
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self) -> None:  # noqa: N802
            self._record()
            with state.lock:
                item = state.objects.get(self.path)
            if item is None:
                self.send_response(404)
                self.end_headers()
                return
            body, ctype = item
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def do_DELETE(self) -> None:  # noqa: N802
            self._record()
            with state.lock:
                state.objects.pop(self.path, None)
            self.send_response(204)
            self.end_headers()

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state, f"http://127.0.0.1:{port}"


def test_settings_https_and_s3_validation(tmp_path: Path) -> None:
    http_settings = make_settings(tmp_path, public_url="http://127.0.0.1:8000")
    with pytest.raises(ConfigError, match="https"):
        validate_settings(http_settings)

    https_settings = make_settings(tmp_path, public_url="https://mobius.example.com")
    assert validate_settings(https_settings) is https_settings

    partial_s3 = make_settings(
        tmp_path,
        public_url="https://mobius.example.com",
        s3_endpoint="https://s3.example.com",
        s3_bucket="mobius-bucket",
    )
    with pytest.raises(ConfigError, match="Partial S3"):
        validate_settings(partial_s3)

    full_s3 = make_settings(
        tmp_path,
        public_url="https://mobius.example.com",
        s3_endpoint="https://s3.example.com",
        s3_bucket="mobius-bucket",
        s3_key="AKIA_TEST_KEY",
        s3_secret="SECRET_TEST_VAL",
    )
    assert validate_settings(full_s3) is full_s3
    secrets = full_s3.secret_values()
    assert "AKIA_TEST_KEY" in secrets
    assert "SECRET_TEST_VAL" in secrets


async def test_local_blob_store_crud_and_traversal_guard(tmp_path: Path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    assert await store.exists("artifacts/sample") is False

    await store.put("artifacts/sample", b"hello-mobius", content_type="text/plain")
    assert await store.exists("artifacts/sample") is True
    assert await store.get("artifacts/sample") == b"hello-mobius"

    await store.delete("artifacts/sample")
    assert await store.exists("artifacts/sample") is False
    with pytest.raises(NotFound):
        await store.get("artifacts/sample")

    with pytest.raises(ToolInputError):
        await store.put("../escape.txt", b"bad")
    with pytest.raises(ToolInputError):
        await store.get("/etc/passwd")


async def test_s3_blob_store_sigv4_and_api_integration(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, api_pool, _ = pg_pools
    server, state, endpoint = _start_fake_s3()
    try:
        # Direct S3BlobStore CRUD + SigV4 header verification
        s3 = S3BlobStore(
            endpoint=endpoint,
            bucket="mobius-test",
            access_key="test-ak",
            secret_key="test-sk",
            region="ap-southeast-1",
        )
        assert await s3.exists("artifacts/direct-1") is False
        await s3.put("artifacts/direct-1", b"payload-123", content_type="text/plain")
        assert await s3.exists("artifacts/direct-1") is True
        assert await s3.get("artifacts/direct-1") == b"payload-123"
        await s3.delete("artifacts/direct-1")
        assert await s3.exists("artifacts/direct-1") is False
        with pytest.raises(NotFound):
            await s3.get("artifacts/direct-1")

        # Verify AWS4-HMAC-SHA256 headers were attached to requests
        assert len(state.requests) >= 5
        for req in state.requests:
            assert req["authorization"].startswith("AWS4-HMAC-SHA256 Credential=test-ak/")
            assert "/ap-southeast-1/s3/aws4_request" in req["authorization"]
            assert req["x-amz-date"].endswith("Z")
            assert len(req["x-amz-content-sha256"]) == 64

        # End-to-end API integration with real Postgres + Fake S3
        settings = make_settings(
            tmp_path,
            public_url="https://mobius.example.com",
            s3_endpoint=endpoint,
            s3_bucket="mobius-test",
            s3_key="test-ak",
            s3_secret="test-sk",
            s3_region="ap-southeast-1",
        )
        user, tok = await create_user_with_session(api_pool, admin_pool, "s3-u", "s3@test.local")
        task = await tasks_store.create(admin_pool, user.id, "s3 artifact task")
        art = await artifacts_store.save(
            admin_pool,
            settings.data_dir,
            task.id,
            "cloud-report.txt",
            b"stored-in-s3",
            blob_store=s3,
        )
        obj_path = f"/mobius-test/{artifact_key(art.id)}"
        assert obj_path in state.objects
        assert not artifacts_store.open_path(settings.data_dir, art).exists()

        app = create_app(settings, run_migrations=False)
        from tests.conftest import FakeBrowser, FakeSandbox

        sandboxes: dict[Any, FakeSandbox] = {}
        browsers: dict[Any, FakeBrowser] = {}

        def _sb_factory(tid: Any) -> FakeSandbox:
            sb = sandboxes.setdefault(tid, FakeSandbox(tid))
            return sb

        def _br_factory(tid: Any) -> FakeBrowser:
            br = browsers.setdefault(tid, FakeBrowser(tid))
            return br

        app.state.sandbox_factory = _sb_factory
        app.state.browser_factory = _br_factory

        screen_path = f"/mobius-test/{artifacts_store.screen_key(task.id)}"
        await s3.put(
            artifacts_store.screen_key(task.id),
            b"\xff\xd8\xffSHOT",
            content_type="image/jpeg",
        )
        assert screen_path in state.objects

        with TestClient(app) as client:
            client.cookies.set(SESSION_COOKIE, tok)
            dl = client.get(f"/v1/artifacts/{art.id}/download")
            assert dl.status_code == 200
            assert dl.content == b"stored-in-s3"
            assert dl.headers["content-security-policy"] == "sandbox; default-src 'none'"

            del_resp = client.delete("/v1/me", headers={"Origin": settings.public_url})
            assert del_resp.status_code == 200
            assert obj_path not in state.objects
            assert screen_path not in state.objects
            assert sandboxes[task.id].destroyed is True
            assert sandboxes[task.id].volume_removed is True
            assert browsers[task.id].destroyed is True
    finally:
        server.shutdown()
        server.server_close()


def test_pwa_manifest_and_sw_served_by_api(tmp_path: Path) -> None:
    web_dist = Path(__file__).resolve().parents[1] / "web" / "dist"
    assert (web_dist / "manifest.webmanifest").is_file(), "Run web build before this test"
    assert (web_dist / "sw.js").is_file(), "Run web build before this test"

    settings = make_settings(tmp_path, public_url="https://mobius.example.com")
    app = create_app(settings, run_migrations=False, web_dist=web_dist)
    with TestClient(app) as client:
        manifest_resp = client.get("/manifest.webmanifest")
        assert manifest_resp.status_code == 200
        assert "application/manifest+json" in manifest_resp.headers["content-type"]
        assert "no-cache" in manifest_resp.headers.get("cache-control", "")
        manifest = json.loads(manifest_resp.text)
        assert manifest["name"] == "Möbius"
        assert manifest["display"] == "standalone"
        sizes = {icon["sizes"] for icon in manifest["icons"]}
        assert {"192x192", "512x512"}.issubset(sizes)

        sw_resp = client.get("/sw.js")
        assert sw_resp.status_code == 200
        assert "no-cache" in sw_resp.headers.get("cache-control", "")
        assert "/v1" in sw_resp.text
        assert "/auth" in sw_resp.text
        assert "__MOBIUS_SW_VERSION__" not in sw_resp.text

        icon_resp = client.get("/icons/icon-192.png")
        assert icon_resp.status_code == 200
        assert icon_resp.content.startswith(b"\x89PNG\r\n\x1a\n")
