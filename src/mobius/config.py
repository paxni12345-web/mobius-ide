"""Application configuration loaded from MOBIUS_* environment variables."""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from mobius.errors import ConfigError

ProviderName = Literal["anthropic", "openai"]


class Settings(BaseSettings):
    """Runtime settings for API, worker, and sandbox manager."""

    model_config = SettingsConfigDict(env_prefix="MOBIUS_", env_file=".env", extra="ignore")

    database_url: str
    api_database_url: str | None = None
    worker_database_url: str | None = None
    webhook_database_url: str | None = None
    environment: Literal["production", "development", "test"] = "production"

    primary_provider: ProviderName = "anthropic"
    fallback_provider: ProviderName | None = None

    @field_validator("fallback_provider", mode="before")
    @classmethod
    def _empty_fallback_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    anthropic_model: str = ""
    openai_model: str = ""
    openai_base_url: str = "https://api.openai.com/v1"

    context_window: int = 128000
    max_output_tokens: int = 8000
    max_steps: int = 100
    max_total_tokens: int = 2000000
    max_seconds: int = 3600
    lease_seconds: int = 60

    sandbox_image: str = "mobius-sandbox:1"
    browser_image: str = "mobius-browser:1"
    sandbox_manager_url: str = "http://sandbox-manager:8080"
    sandbox_token: SecretStr = SecretStr("")
    require_approval: list[str] = Field(default_factory=list)

    brave_api_key: SecretStr = SecretStr("")
    egress_proxy: str = "http://proxy:3128"
    browser_egress_proxy: str = ""

    data_dir: Path = Path("./data")
    browser_trusted_domains: list[str] = Field(default_factory=list)

    # Cloud object storage (S3-compatible) for artifacts and screenshots (spec 30)
    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_key: SecretStr = SecretStr("")
    s3_secret: SecretStr = SecretStr("")
    s3_region: str = "us-east-1"

    worker_concurrency: int = 4

    # Round C & spec 30: multi-user auth (Google OIDC; public_url requires HTTPS)
    public_url: str = "https://mobius.example.com"
    artifact_origin: str = ""
    allowed_origins: list[str] = Field(default_factory=list)
    google_client_id: str = ""
    google_client_secret: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")
    cookie_secure: bool = True
    cookie_samesite: Literal["lax", "none"] = "lax"

    # Round C: Stripe billing & credits (spec 19)
    stripe_secret_key: SecretStr = SecretStr("")
    stripe_webhook_secret: SecretStr = SecretStr("")
    credit_packs: dict[str, int] = Field(default_factory=dict)
    model_prices: dict[str, dict[str, int]] = Field(default_factory=dict)
    web_search_credit_cost: int = 5
    sandbox_minute_credit_cost: int = 1

    # Round C: public launch limits (spec 21)
    rate_limit_per_minute: int = 30
    max_concurrent_tasks_per_user: int = 2
    daily_credit_cap: int = 100000

    # Sandbox manager runtime, retention, quotas, and CPU guard (specs 20, 23)
    sandbox_bind_host: str = "127.0.0.1"
    sandbox_bind_port: int = 8080
    sandbox_network: str = "mobius-box"
    browser_network: str = "mobius-egress"
    kata_runtime: str = "io.containerd.kata.v2"
    sandbox_data_dir: Path = Path("./data/sandbox-state")
    workspace_quota_bytes: int = 2 * 1024 * 1024 * 1024
    workspace_quota_mode: Literal["loop", "volume"] = "loop"
    daily_egress_bytes_cap: int = 2 * 1024 * 1024 * 1024
    cpu_limit: float = 2.0
    cpu_sustained_seconds: int = 600
    cpu_high_threshold_percent: float = 95.0
    admin_alert_webhook: str = ""
    idle_vm_seconds: int = 900
    volume_retention_days: int = 30
    sandbox_tls_cert: str = ""
    sandbox_tls_key: str = ""
    sandbox_tls_ca: str = ""
    metadata_check_ip: str = "169.254.169.254"
    internal_check_host: str = "172.30.0.1"

    def secret_values(self) -> tuple[str, ...]:
        """Return non-empty secret strings for log/error redaction."""
        candidates = (
            self.anthropic_api_key,
            self.openai_api_key,
            self.sandbox_token,
            self.brave_api_key,
            self.s3_key,
            self.s3_secret,
            self.google_client_secret,
            self.session_secret,
            self.stripe_secret_key,
            self.stripe_webhook_secret,
        )
        out: list[str] = []
        for s in candidates:
            if s is not None:
                val = s.get_secret_value()
                if val:
                    out.append(val)
        return tuple(out)


def _validate_provider(settings: Settings, name: ProviderName) -> None:
    if name == "anthropic":
        key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else ""
        if not key:
            raise ConfigError("MOBIUS_ANTHROPIC_API_KEY is required when using anthropic provider")
        if not settings.anthropic_model.strip():
            raise ConfigError("MOBIUS_ANTHROPIC_MODEL is required when using anthropic provider")
    elif name == "openai":
        key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else ""
        if not key:
            raise ConfigError("MOBIUS_OPENAI_API_KEY is required when using openai provider")
        if not settings.openai_model.strip():
            raise ConfigError("MOBIUS_OPENAI_MODEL is required when using openai provider")


def validate_settings(settings: Settings) -> Settings:
    """Validate provider credentials/models and public-launch invariants."""
    _validate_provider(settings, settings.primary_provider)
    if settings.fallback_provider is not None:
        _validate_provider(settings, settings.fallback_provider)
    parsed_public = urlparse(settings.public_url.strip())
    if parsed_public.scheme.lower() != "https" or not parsed_public.netloc:
        raise ConfigError("MOBIUS_PUBLIC_URL must use https:// (spec 30)")
    parsed_proxy = urlparse(settings.egress_proxy.strip())
    if parsed_proxy.scheme.lower() not in {"http", "https"} or not parsed_proxy.netloc:
        raise ConfigError("MOBIUS_EGRESS_PROXY must be a valid http:// or https:// URL")
    s3_fields = (
        settings.s3_endpoint.strip(),
        settings.s3_bucket.strip(),
        settings.s3_key.get_secret_value().strip(),
        settings.s3_secret.get_secret_value().strip(),
    )
    if any(s3_fields) and not all(s3_fields):
        raise ConfigError(
            "Partial S3 configuration: set s3_endpoint, s3_bucket, s3_key, and s3_secret together"
        )
    if settings.browser_trusted_domains:
        raise ConfigError(
            "MOBIUS_BROWSER_TRUSTED_DOMAINS must be empty in public-launch mode (spec 21)"
        )
    if settings.max_output_tokens >= settings.context_window:
        raise ConfigError("MOBIUS_MAX_OUTPUT_TOKENS must be smaller than MOBIUS_CONTEXT_WINDOW")
    if settings.environment == "production":
        if not (settings.api_database_url or "").strip():
            raise ConfigError(
                "MOBIUS_API_DATABASE_URL is required in production (non-owner NOBYPASSRLS role)"
            )
        if settings.stripe_webhook_secret.get_secret_value().strip() and not (
            settings.webhook_database_url or ""
        ).strip():
            raise ConfigError(
                "MOBIUS_WEBHOOK_DATABASE_URL is required in production "
                "when Stripe webhook is configured"
            )
    if settings.worker_concurrency < 1:
        raise ConfigError("MOBIUS_WORKER_CONCURRENCY must be >= 1")
    return settings


def load_settings() -> Settings:
    """Load and validate Settings from environment variables."""
    try:
        settings = Settings()  # type: ignore[call-arg]
    except Exception as exc:
        raise ConfigError(str(exc)) from exc
    return validate_settings(settings)
