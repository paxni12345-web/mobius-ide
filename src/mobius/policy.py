"""Tool execution policy (specs 06, 12, 17)."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlparse

Verdict = Literal["allow", "ask", "deny"]

_READ_ONLY_BROWSER = frozenset(
    {"browser_open", "browser_snapshot", "browser_scroll", "browser_back"}
)


def _is_trusted_domain(url: str | None, trusted_domains: list[str] | None) -> bool:
    if not url or not trusted_domains:
        return False
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    for raw in trusted_domains:
        domain = raw.strip().lower().lstrip(".")
        if domain and (host == domain or host.endswith("." + domain)):
            return True
    return False


def check(
    tool: str,
    args: dict[str, Any],
    require_approval: list[str],
    *,
    element: dict[str, Any] | None = None,
    url: str | None = None,
    trusted_domains: list[str] | None = None,
) -> tuple[Verdict, str]:
    """Return (verdict, reason) for a tool invocation."""
    name = tool.strip()
    if not name:
        return ("deny", "Empty tool name")

    # Spec 17: saving persistent memory always requires user approval.
    if name == "memory_save":
        return ("ask", "Saving persistent memory requires user approval")

    if name in require_approval:
        return ("ask", f"Tool '{name}' requires approval")

    # Spec 12 layer-1 browser approval policy.
    if name in _READ_ONLY_BROWSER:
        return ("allow", "read-only browser action")

    if name == "browser_type":
        if bool(args.get("submit", False)):
            if _is_trusted_domain(url, trusted_domains):
                return ("allow", "trusted domain submit")
            return ("ask", "Submitting form in browser requires approval")
        return ("allow", "typing without submit")

    if name == "browser_click":
        if _is_trusted_domain(url, trusted_domains):
            return ("allow", "trusted domain click")
        if element is not None:
            role = str(element.get("role", "")).lower()
            href = str(element.get("href", "")).strip()
            if role == "link" and urlparse(href).scheme.lower() in {"http", "https"}:
                return ("allow", "clicking safe http/https link")
            elem_name = str(element.get("name", "")).strip() or role or "element"
            return ("ask", f"Clicking browser element '{elem_name}' requires approval")
        return ("ask", "Clicking unknown browser element requires approval")

    return ("allow", "allowed")
