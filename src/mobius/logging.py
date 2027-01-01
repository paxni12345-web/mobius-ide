"""Structured JSON line logging with secret scrubbing."""

from __future__ import annotations

import json
import logging
import re
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

current_task_id: ContextVar[str | None] = ContextVar("mobius_task_id", default=None)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{12,}"),
    re.compile(r"rk_(?:live|test)_[A-Za-z0-9]{12,}"),
    re.compile(r"sk_(?:live|test)_[A-Za-z0-9]{12,}"),
    re.compile(r"whsec_[A-Za-z0-9]{12,}"),
    re.compile(r"BSA[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)(x-api-key\s*[:=]\s*[\"']?)[^\s\"',}]+"),
    re.compile(r"(?i)(x-subscription-token\s*[:=]\s*[\"']?)[^\s\"',}]+"),
)

_configured_secrets: list[str] = []


def register_secrets(secrets: tuple[str, ...]) -> None:
    """Register secret values to scrub from logs and failure reasons."""
    seen = set(_configured_secrets)
    for value in secrets:
        if len(value) >= 6 and value not in seen:
            _configured_secrets.append(value)
            seen.add(value)


def redact_secrets(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Scrub known secret values and common credential token patterns from text."""
    result = text
    for secret in (*_configured_secrets, *extra_secrets):
        if len(secret) >= 6 and secret in result:
            result = result.replace(secret, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            result = pattern.sub(r"\1[REDACTED]", result)
        else:
            result = pattern.sub("[REDACTED]", result)
    return result


class JsonFormatter(logging.Formatter):
    """Formats log records as single-line UTC JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_secrets(record.getMessage()),
        }
        task_id = getattr(record, "task_id", None) or current_task_id.get()
        if task_id is not None:
            payload["task_id"] = str(task_id)
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            for key, value in extra_fields.items():
                if key.lower() in {"api_key", "authorization", "token", "secret", "password"}:
                    payload[key] = "[REDACTED]"
                elif isinstance(value, str):
                    payload[key] = redact_secrets(value)
                else:
                    payload[key] = value
        if record.exc_info:
            payload["exc"] = redact_secrets(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    """Configure root logger for structured JSON line output on stdout."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
