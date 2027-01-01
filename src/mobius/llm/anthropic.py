"""Anthropic Messages API adapter (no extended thinking in Phase 1)."""

from __future__ import annotations

from typing import Any

import httpx

from mobius.errors import LLMError
from mobius.llm.base import merge_roles, raise_for_llm_status
from mobius.types import (
    LLMResponse,
    Message,
    StopReason,
    TextBlock,
    ToolResultBlock,
    ToolSpec,
    ToolUseBlock,
    Usage,
)

ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"


def _encode_messages(messages: list[Message]) -> list[dict[str, Any]]:
    encoded: list[dict[str, Any]] = []
    for msg in merge_roles(messages):
        blocks: list[dict[str, Any]] = []
        for block in msg.content:
            if isinstance(block, TextBlock):
                blocks.append({"type": "text", "text": block.text})
            elif isinstance(block, ToolUseBlock):
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": block.id,
                        "name": block.name,
                        "input": block.input,
                    }
                )
            elif isinstance(block, ToolResultBlock):
                blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.tool_use_id,
                        "content": block.content,
                        "is_error": block.is_error,
                    }
                )
        encoded.append({"role": msg.role, "content": blocks})
    return encoded


def _decode_response(data: dict[str, Any]) -> LLMResponse:
    blocks: list[TextBlock | ToolUseBlock] = []
    for item in data.get("content", []):
        if not isinstance(item, dict):
            continue
        btype = item.get("type")
        if btype == "text":
            blocks.append(TextBlock(text=str(item.get("text", ""))))
        elif btype == "tool_use":
            raw_input = item.get("input")
            blocks.append(
                ToolUseBlock(
                    id=str(item.get("id", "")),
                    name=str(item.get("name", "")),
                    input=raw_input if isinstance(raw_input, dict) else {},
                )
            )

    raw_stop = str(data.get("stop_reason") or "")
    stop: StopReason
    if raw_stop == "tool_use":
        stop = "tool_use"
    elif raw_stop == "max_tokens":
        stop = "max_tokens"
    else:
        stop = "end"

    raw_usage_obj = data.get("usage")
    raw_usage: dict[str, Any] = raw_usage_obj if isinstance(raw_usage_obj, dict) else {}
    input_tokens = (
        int(raw_usage.get("input_tokens", 0))
        + int(raw_usage.get("cache_read_input_tokens", 0))
        + int(raw_usage.get("cache_creation_input_tokens", 0))
    )
    output_tokens = int(raw_usage.get("output_tokens", 0))
    return LLMResponse(
        blocks=blocks,
        stop=stop,
        usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
    )


class AnthropicProvider:
    """Anthropic Messages API provider."""

    name = "anthropic"

    def __init__(self, api_key: str, model: str, client: httpx.AsyncClient) -> None:
        self._api_key = api_key
        self.model = model
        self._client = client

    async def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> LLMResponse:
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": _encode_messages(messages),
        }
        if tools:
            body["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                }
                for t in tools
            ]
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        try:
            resp = await self._client.post(ANTHROPIC_API_URL, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMError(f"Anthropic timeout: {exc}", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise LLMError(f"Anthropic network error: {exc}", retryable=True) from exc

        if resp.status_code >= 400:
            raise_for_llm_status(resp.status_code, resp.text, resp.headers.get("retry-after"))

        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMError(f"Invalid JSON from Anthropic: {exc}", retryable=True) from exc
        if not isinstance(data, dict):
            raise LLMError("Unexpected non-object response from Anthropic", retryable=True)
        return _decode_response(data)
