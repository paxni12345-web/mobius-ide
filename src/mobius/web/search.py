"""Brave Search API client with 429 retry x2 (spec 11)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import httpx

from mobius.errors import ToolInputError

BRAVE_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


async def brave_search(
    http: httpx.AsyncClient,
    key: str,
    query: str,
    count: int = 8,
) -> list[SearchResult]:
    """Query Brave Web Search API; retries 429 up to 2 times."""
    if not key:
        raise ToolInputError("MOBIUS_BRAVE_API_KEY is not configured")
    clean_count = max(1, min(int(count), 20))
    headers = {
        "X-Subscription-Token": key,
        "Accept": "application/json",
    }
    params: dict[str, str | int] = {"q": query, "count": clean_count}

    resp: httpx.Response | None = None
    for attempt in range(3):
        resp = await http.get(BRAVE_SEARCH_URL, params=params, headers=headers, timeout=30.0)
        if resp.status_code == 429 and attempt < 2:
            await asyncio.sleep(1.0 * (attempt + 1))
            continue
        break

    assert resp is not None
    if resp.status_code >= 400:
        raise ToolInputError(f"Brave search HTTP {resp.status_code}: {resp.text[:200]}")

    data = resp.json()
    results: list[SearchResult] = []
    web_section = data.get("web") if isinstance(data, dict) else None
    items = web_section.get("results", []) if isinstance(web_section, dict) else []
    for item in items[:clean_count]:
        if not isinstance(item, dict):
            continue
        results.append(
            SearchResult(
                title=str(item.get("title", "")),
                url=str(item.get("url", "")),
                snippet=str(item.get("description", "")),
            )
        )
    return results
