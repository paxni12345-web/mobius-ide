"""FastAPI app factory with CSP/HSTS/Origin middleware, lifespan, and static web/dist serving."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from mobius.api.auth import _origin_of, check_origin
from mobius.api.auth import router as auth_router
from mobius.api.limits import RateLimiter
from mobius.api.notifier import Notifier
from mobius.api.routes import router as api_router
from mobius.config import Settings, load_settings
from mobius.errors import ConfigError
from mobius.logging import configure_logging, register_secrets
from mobius.store import artifacts as artifacts_store
from mobius.store import db


def create_app(
    settings: Settings,
    *,
    run_migrations: bool = True,
    web_dist: Path | None = None,
) -> FastAPI:
    """Create the Möbius.ide FastAPI app enforcing RLS via api_database_url."""
    register_secrets(settings.secret_values())

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        admin_url = settings.database_url
        api_url_raw = (settings.api_database_url or "").strip()
        webhook_url_raw = (settings.webhook_database_url or "").strip()
        if settings.environment == "production":
            if not api_url_raw:
                raise ConfigError(
                    "MOBIUS_API_DATABASE_URL is required in production (non-owner NOBYPASSRLS role)"
                )
            if settings.stripe_webhook_secret.get_secret_value().strip() and not webhook_url_raw:
                raise ConfigError(
                    "MOBIUS_WEBHOOK_DATABASE_URL is required in production "
                    "when Stripe webhook is configured"
                )

        api_url = api_url_raw or admin_url
        admin_pool = await db.create_pool(admin_url, min_size=1, max_size=5)
        api_pool = admin_pool
        webhook_pool = None
        try:
            if run_migrations:
                migrations_dir = await asyncio.to_thread(db.find_repo_dir, "migrations")
                if migrations_dir is not None:
                    await db.migrate(admin_pool, migrations_dir)

            if api_url != admin_url:
                api_pool = await db.create_pool(api_url, min_size=1, max_size=15)
            if webhook_url_raw:
                if webhook_url_raw == admin_url:
                    webhook_pool = admin_pool
                elif webhook_url_raw == api_url:
                    webhook_pool = api_pool
                else:
                    webhook_pool = await db.create_pool(webhook_url_raw, min_size=1, max_size=5)

            if settings.environment == "production":
                await db.verify_api_role_rls(api_pool, role_label="API")
                if webhook_pool is not None:
                    await db.verify_api_role_rls(webhook_pool, role_label="Webhook")
        except BaseException:
            if webhook_pool is not None and webhook_pool not in (admin_pool, api_pool):
                await webhook_pool.close()
            if api_pool is not admin_pool:
                await api_pool.close()
            await admin_pool.close()
            raise

        notifier = Notifier(admin_url)
        await notifier.start()
        http = httpx.AsyncClient(timeout=30.0)
        sandbox_http = httpx.AsyncClient(timeout=660.0, verify=settings.sandbox_tls_ca or True)
        blob_store = artifacts_store.build_blob_store(settings, client=http)

        app.state.admin_pool = admin_pool
        app.state.api_pool = api_pool
        app.state.webhook_pool = webhook_pool
        app.state.notifier = notifier
        app.state.http = http
        app.state.sandbox_http = sandbox_http
        app.state.blob_store = blob_store
        app.state.rate_limiter = RateLimiter(settings.rate_limit_per_minute)
        try:
            yield
        finally:
            await notifier.stop()
            await sandbox_http.aclose()
            await http.aclose()
            if webhook_pool is not None and webhook_pool not in (admin_pool, api_pool):
                await webhook_pool.close()
            if api_pool is not admin_pool:
                await api_pool.close()
            await admin_pool.close()

    app = FastAPI(title="Möbius.ide API", lifespan=lifespan)
    app.state.settings = settings
    app.state.rate_limiter = RateLimiter(settings.rate_limit_per_minute)

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.url.path.startswith("/v1/") or request.url.path == "/auth/logout":
            try:
                check_origin(request, settings)
            except Exception as exc:
                status = getattr(exc, "status_code", 403)
                detail = getattr(exc, "detail", "Origin mismatch")
                return JSONResponse({"detail": detail}, status_code=status)

        resp: Response = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault(
            "Strict-Transport-Security", "max-age=63072000; includeSubDomains"
        )
        resp.headers.setdefault(
            "Content-Security-Policy",
            (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "img-src 'self' data: blob:; "
                "connect-src 'self'; "
                "frame-src 'self' blob: data:; "
                "worker-src 'self'; "
                "manifest-src 'self'; "
                "object-src 'none'; "
                "base-uri 'self'; "
                "frame-ancestors 'none'"
            ),
        )
        return resp

    if settings.allowed_origins:
        origins = sorted(
            {
                _origin_of(settings.public_url),
                *(_origin_of(o) for o in settings.allowed_origins if o.strip()),
            }
        )
        # Registered after @app.middleware("http") so CORS wraps security_middleware and OPTIONS.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.include_router(auth_router)
    app.include_router(api_router)

    dist_dir = web_dist or db.find_repo_dir("web/dist")
    if dist_dir is not None and dist_dir.is_dir():
        assets_dir = dist_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")
        icons_dir = dist_dir / "icons"
        if icons_dir.is_dir():
            app.mount("/icons", StaticFiles(directory=icons_dir), name="icons")

        manifest_file = dist_dir / "manifest.webmanifest"
        if manifest_file.is_file():

            @app.get("/manifest.webmanifest", include_in_schema=False)
            async def serve_manifest() -> FileResponse:
                return FileResponse(
                    manifest_file,
                    media_type="application/manifest+json",
                    headers={"Cache-Control": "no-cache"},
                )

        sw_file = dist_dir / "sw.js"
        if sw_file.is_file():

            @app.get("/sw.js", include_in_schema=False)
            async def serve_sw() -> FileResponse:
                return FileResponse(
                    sw_file,
                    media_type="application/javascript",
                    headers={"Cache-Control": "no-cache"},
                )

        @app.get("/", include_in_schema=False)
        async def serve_index() -> FileResponse:
            return FileResponse(
                dist_dir / "index.html",
                headers={"Cache-Control": "no-cache"},
            )

    return app


def app_factory() -> FastAPI:
    """Entrypoint for `uvicorn mobius.api.app:app_factory --factory` (spec 09)."""
    configure_logging()
    return create_app(load_settings())
