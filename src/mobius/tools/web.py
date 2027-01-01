"""Web search and web fetch tools wrapped in <untrusted> tags (spec 11, 19)."""

from __future__ import annotations

import html
import re
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from mobius.store import billing as billing_store
from mobius.tools.base import ToolContext, ToolOutput
from mobius.types import ToolSpec
from mobius.web.fetch import fetch as web_fetch_impl
from mobius.web.search import brave_search

_CLOSING_UNTRUSTED_RE = re.compile(r"</\s*untrusted\s*>", re.IGNORECASE)
_OPENING_UNTRUSTED_RE = re.compile(r"<\s*untrusted\b", re.IGNORECASE)


def wrap_untrusted(source: str, content: str) -> str:
    """Wrap external content in <untrusted source="...">...</untrusted> escaping nested tags."""
    safe_source = html.escape(source, quote=True)
    safe_body = _CLOSING_UNTRUSTED_RE.sub("&lt;/untrusted&gt;", content)
    safe_body = _OPENING_UNTRUSTED_RE.sub("&lt;untrusted", safe_body)
    return f'<untrusted source="{safe_source}">\n{safe_body}\n</untrusted>'


class WebSearchArgs(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    count: int = Field(default=8, ge=1, le=20)


class WebSearchTool:
    spec = ToolSpec(
        name="web_search",
        description=(
            "Search the web via Brave Search API; "
            "returns title, url, and snippet wrapped as untrusted data."
        ),
        input_schema={},
    )
    idempotent = True
    Args = WebSearchArgs

    async def run(self, ctx: ToolContext, args: WebSearchArgs) -> ToolOutput:
        key = ctx.settings.brave_api_key.get_secret_value()
        results = await brave_search(ctx.http, key, args.query, args.count)

        if ctx.user_id is not None and ctx.settings.web_search_credit_cost > 0:
            await billing_store.record_usage_charge(
                ctx.pool,
                ctx.user_id,
                ctx.settings.web_search_credit_cost,
                "web_search",
                f"search:{ctx.task_id}:{uuid4()}",
            )

        lines = [f"- {r.title}\n  URL: {r.url}\n  Snippet: {r.snippet}" for r in results]
        body = "\n".join(lines) if lines else "(no results)"
        return ToolOutput(content=wrap_untrusted(f"brave:{args.query}", body))


class WebFetchArgs(BaseModel):
    url: str = Field(min_length=1)
    offset: int = Field(default=0, ge=0)


class WebFetchTool:
    spec = ToolSpec(
        name="web_fetch",
        description=(
            "Fetch a public http/https URL through egress proxy; "
            "returns up to 30,000 chars from offset."
        ),
        input_schema={},
    )
    idempotent = True
    Args = WebFetchArgs

    async def run(self, ctx: ToolContext, args: WebFetchArgs) -> ToolOutput:
        final_url, text = await web_fetch_impl(
            args.url,
            ctx.settings.egress_proxy,
            sandbox=ctx.sandbox,
        )
        sliced = text[args.offset : args.offset + 30000]
        header = f"final_url={final_url} total_chars={len(text)} offset={args.offset}\n"
        return ToolOutput(content=wrap_untrusted(final_url, header + sliced))


def web_tools() -> list[Any]:
    return [WebSearchTool(), WebFetchTool()]
