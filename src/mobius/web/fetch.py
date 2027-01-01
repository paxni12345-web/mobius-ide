"""Safe HTTP/HTTPS fetch routed via egress proxy with DNS/redirect SSRF guards (spec 11, 16)."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
import trafilatura

from mobius.errors import ToolInputError

MAX_REDIRECTS = 5
MAX_BYTES = 5 * 1024 * 1024  # 5 MB
TIMEOUT_S = 30.0

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_forbidden_ip(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return True
    return False


async def validate_public_url(url: str, *, allow_proxy_dns: bool = False) -> str:
    """Validate http/https scheme and verify resolved DNS IPs are all public."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ToolInputError(f"Unsupported URL scheme: {parsed.scheme!r} (only http/https allowed)")
    host = parsed.hostname
    if not host:
        raise ToolInputError(f"URL is missing hostname: {url}")

    # Direct IP literal check before DNS lookup.
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if _is_forbidden_ip(host):
            raise ToolInputError(f"Blocked non-public IP address: {host}")
        return url

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo,
            host,
            port,
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        if allow_proxy_dns:
            # Isolated --internal networks have no local DNS; Squid resolves and enforces
            # denied_ipv4/denied_ipv6/to_localhost ACLs after DNS resolution.
            return url
        raise ToolInputError(f"DNS resolution failed for {host}: {exc}") from exc

    if not infos:
        raise ToolInputError(f"DNS returned no addresses for {host}")

    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0])
        if _is_forbidden_ip(ip_str):
            raise ToolInputError(f"Blocked non-public destination {ip_str} for host {host}")
    return url


def _extract_html(html_text: str, url: str) -> str:
    extracted = trafilatura.extract(
        html_text,
        url=url,
        include_links=True,
        include_tables=True,
    )
    return extracted if extracted else html_text


async def fetch(
    url: str,
    proxy: str,
    *,
    sandbox: Any | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[str, str]:
    """Fetch public http/https URL via egress proxy with redirect/IP/size/timeout guards.

    Returns (final_url, extracted_text). PDFs are saved to /workspace/downloads/.
    """
    use_proxy = transport is None and bool(proxy and proxy.strip())
    current_url = await validate_public_url(url, allow_proxy_dns=use_proxy)

    client_kwargs: dict[str, Any] = {
        "follow_redirects": False,
        "timeout": TIMEOUT_S,
        "headers": {"User-Agent": "MobiusIDE/0.1 (+https://mobius.local)"},
    }
    if transport is not None:
        client_kwargs["transport"] = transport
    elif use_proxy:
        client_kwargs["proxy"] = proxy.strip()
    else:
        raise ToolInputError("egress_proxy is required for web_fetch")

    async with httpx.AsyncClient(**client_kwargs) as client:
        for hop in range(MAX_REDIRECTS + 1):
            async with client.stream("GET", current_url) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    if hop >= MAX_REDIRECTS:
                        raise ToolInputError("Too many redirects (max 5)")
                    location = resp.headers.get("location")
                    if not location:
                        raise ToolInputError("Redirect response missing Location header")
                    next_url = urljoin(current_url, location)
                    current_url = await validate_public_url(next_url, allow_proxy_dns=use_proxy)
                    continue

                if resp.status_code >= 400:
                    raise ToolInputError(f"HTTP {resp.status_code} fetching {current_url}")

                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise ToolInputError(f"Response exceeds {MAX_BYTES} byte limit")
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
                ctype = (resp.headers.get("content-type") or "").lower()

                if "application/pdf" in ctype or current_url.lower().endswith(".pdf"):
                    if sandbox is None:
                        return (
                            current_url,
                            f"[PDF downloaded ({len(raw_bytes)} bytes); no sandbox attached]",
                        )
                    parsed = urlparse(current_url)
                    base_name = (
                        Path(parsed.path).name
                        or f"download-{hashlib.sha256(current_url.encode()).hexdigest()[:12]}.pdf"
                    )
                    if not base_name.lower().endswith(".pdf"):
                        base_name += ".pdf"
                    dest_path = f"/workspace/downloads/{base_name}"
                    await sandbox.write_file(dest_path, raw_bytes)
                    return (
                        current_url,
                        f"PDF saved to {dest_path} ({len(raw_bytes)} bytes)",
                    )

                encoding = resp.encoding or "utf-8"
                text = raw_bytes.decode(encoding, errors="replace")
                if "html" in ctype or text.lstrip()[:64].lower().startswith(("<!doctype", "<html")):
                    extracted = await asyncio.to_thread(_extract_html, text, current_url)
                    return (current_url, extracted)
                return (current_url, text)

    raise ToolInputError("Too many redirects (max 5)")
