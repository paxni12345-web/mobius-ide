"""Google OIDC auth, PKCE/state/nonce cookie, session deps, and Origin CSRF check (spec 18)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlparse

import asyncpg
from authlib.integrations.httpx_client import AsyncOAuth2Client
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from joserfc import jwk, jwt

from mobius.config import Settings
from mobius.store import users as users_store
from mobius.types import User

SESSION_COOKIE = "mobius_session"
OIDC_STATE_COOKIE = "mobius_oidc_state"
SESSION_MAX_AGE = 7 * 24 * 3600
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"

router = APIRouter(prefix="/auth", tags=["auth"])


def _origin_of(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def check_origin(request: Request, settings: Settings) -> None:
    """Enforce Origin == public_url (or allowed_origins) on non-GET/HEAD/OPTIONS requests."""
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    if request.url.path == "/webhooks/stripe":
        return
    origin = request.headers.get("origin")
    allowed = {_origin_of(settings.public_url)}
    for extra in settings.allowed_origins:
        if extra.strip():
            allowed.add(_origin_of(extra))
    if not origin or _origin_of(origin) not in allowed:
        raise HTTPException(status_code=403, detail="Origin mismatch")


def _sign_state(payload: dict[str, object], secret: str) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    sig = hmac.new(secret.encode("utf-8"), raw.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def _verify_state(token: str, secret: str) -> dict[str, object] | None:
    parts = token.split(".", 1)
    if len(parts) != 2:
        return None
    raw, sig = parts
    expected = hmac.new(secret.encode("utf-8"), raw.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if float(data.get("exp", 0)) < time.time():
        return None
    return data


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _get_api_pool(request: Request) -> asyncpg.Pool:
    pool: asyncpg.Pool = request.app.state.api_pool
    return pool


async def current_user(request: Request) -> User:
    """FastAPI dependency validating the HttpOnly session cookie against PostgreSQL."""
    raw_token = request.cookies.get(SESSION_COOKIE)
    if not raw_token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    pool = _get_api_pool(request)
    user = await users_store.get_session_user(pool, raw_token)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    return user


async def require_admin(user: User = Depends(current_user)) -> User:  # noqa: B008
    """FastAPI dependency requiring role == 'admin'."""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


@router.get("/login")
async def login(request: Request) -> Response:
    settings = _get_settings(request)
    if not settings.google_client_id or not settings.session_secret.get_secret_value():
        raise HTTPException(status_code=503, detail="Google OIDC is not configured")

    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    code_verifier, code_challenge = _pkce_pair()
    redirect_uri = f"{settings.public_url.rstrip('/')}/auth/callback"

    oauth = AsyncOAuth2Client(
        client_id=settings.google_client_id,
        redirect_uri=redirect_uri,
        scope="openid email profile",
    )
    auth_url, _ = oauth.create_authorization_url(
        GOOGLE_AUTH_URL,
        state=state,
        nonce=nonce,
        code_challenge=code_challenge,
        code_challenge_method="S256",
    )
    signed = _sign_state(
        {
            "state": state,
            "nonce": nonce,
            "verifier": code_verifier,
            "exp": time.time() + 600,
        },
        settings.session_secret.get_secret_value(),
    )
    resp = RedirectResponse(url=auth_url, status_code=302)
    resp.set_cookie(
        OIDC_STATE_COOKIE,
        signed,
        max_age=600,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )
    return resp


@router.get("/callback")
async def callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
) -> Response:
    settings = _get_settings(request)
    secret = settings.session_secret.get_secret_value()
    if not code or not state or not secret:
        raise HTTPException(status_code=400, detail="Missing OIDC callback parameters")

    raw_cookie = request.cookies.get(OIDC_STATE_COOKIE)
    saved = _verify_state(raw_cookie, secret) if raw_cookie else None
    if saved is None or not hmac.compare_digest(str(saved.get("state", "")), state):
        raise HTTPException(status_code=400, detail="Invalid OIDC state")

    redirect_uri = f"{settings.public_url.rstrip('/')}/auth/callback"
    async with AsyncOAuth2Client(
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret.get_secret_value(),
        redirect_uri=redirect_uri,
    ) as oauth:
        token = await oauth.fetch_token(
            GOOGLE_TOKEN_URL,
            code=code,
            code_verifier=str(saved.get("verifier", "")),
        )

    id_token = token.get("id_token")
    if not isinstance(id_token, str):
        raise HTTPException(status_code=400, detail="Missing id_token")

    jwks_resp = await request.app.state.http.get(GOOGLE_JWKS_URL, timeout=15.0)
    jwks_resp.raise_for_status()
    key_set = jwk.KeySet.import_key_set(jwks_resp.json())
    decoded = jwt.decode(id_token, key_set)
    claims_req = jwt.JWTClaimsRegistry(
        aud={"essential": True, "value": settings.google_client_id},
        iss={
            "essential": True,
            "values": ["https://accounts.google.com", "accounts.google.com"],
        },
        nonce={"essential": True, "value": str(saved.get("nonce", ""))},
    )
    claims_req.validate(decoded.claims)
    claims = decoded.claims

    google_sub = str(claims.get("sub", ""))
    email = str(claims.get("email", ""))
    if not google_sub or not email:
        raise HTTPException(status_code=400, detail="Incomplete Google identity claims")

    pool = _get_api_pool(request)
    user = await users_store.upsert_google_user(pool, google_sub, email)
    if user.disabled:
        raise HTTPException(status_code=403, detail="Account disabled")

    session_token = await users_store.create_session(pool, user.id)
    resp = RedirectResponse(url="/", status_code=302)
    resp.delete_cookie(OIDC_STATE_COOKIE)
    resp.set_cookie(
        SESSION_COOKIE,
        session_token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
    )
    return resp


@router.post("/logout")
async def logout(request: Request, response: Response) -> dict[str, bool]:
    settings = _get_settings(request)
    check_origin(request, settings)
    raw_token = request.cookies.get(SESSION_COOKIE)
    if raw_token:
        await users_store.delete_session(_get_api_pool(request), raw_token)
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}
