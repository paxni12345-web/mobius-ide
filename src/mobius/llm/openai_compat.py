"""OpenAI-compatible Chat Completions adapter."""

from __future__ import annotations

import json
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


def _encode_messages(system: str, messages: list[Message]) -> list[dict[str, Any]]:
    encoded: list[dict[str, Any]] = []
    if system:
        encoded.append({"role": "system", "content": system})

    for msg in merge_roles(messages):
        if msg.role == "assistant":
            texts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for block in msg.content:
                if isinstance(block, TextBlock):
                    texts.append(block.text)
                elif isinstance(block, ToolUseBlock):
                    tool_calls.append(
                        {
                            "id": block.id,
                            "type": "function",
                            "function": {
                                "name": block.name,
                                "arguments": json.dumps(block.input, ensure_ascii=False),
                            },
                        }
                    )
            entry: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(texts) if texts else None,
            }
            if tool_calls:
                entry["tool_calls"] = tool_calls
            encoded.append(entry)
        else:
            user_texts: list[str] = []
            for block in msg.content:
                if isinstance(block, ToolResultBlock):
                    content = f"ERROR: {block.content}" if block.is_error else block.content
                    encoded.append(
                        {
                            "role": "tool",
                            "tool_call_id": block.tool_use_id,
                            "content": content,
                        }
                    )
                elif isinstance(block, TextBlock):
                    user_texts.append(block.text)
            if user_texts:
                encoded.append({"role": "user", "content": "\n".join(user_texts)})
    return encoded


def _decode_response(data: dict[str, Any]) -> LLMResponse:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMError("OpenAI response missing choices", retryable=True)
    choice = choices[0]
    message = choice.get("message") if isinstance(choice, dict) else None
    if not isinstance(message, dict):
        raise LLMError("OpenAI response missing message", retryable=True)

    blocks: list[TextBlock | ToolUseBlock] = []
    content = message.get("content")
    if isinstance(content, str) and content:
        blocks.append(TextBlock(text=content))

    raw_calls = message.get("tool_calls") or []
    if isinstance(raw_calls, list):
        for tc in raw_calls:
            if not isinstance(tc, dict):
                continue
            fn_obj = tc.get("function")
            fn: dict[str, Any] = fn_obj if isinstance(fn_obj, dict) else {}
            raw_args = fn.get("arguments", "{}")
            parsed_args: dict[str, Any]
            if isinstance(raw_args, dict):
                parsed_args = raw_args
            else:
                raw_str = str(raw_args)
                try:
                    loaded = json.loads(raw_str) if raw_str.strip() else {}
                except ValueError:
                    parsed_args = {"_invalid_json": raw_str}
                else:
                    parsed_args = loaded if isinstance(loaded, dict) else {"_invalid_json": raw_str}
            blocks.append(
                ToolUseBlock(
                    id=str(tc.get("id", "")),
                    name=str(fn.get("name", "")),
                    input=parsed_args,
                )
            )

    raw_finish = str(choice.get("finish_reason") or "")
    stop: StopReason
    if raw_finish == "tool_calls":
        stop = "tool_use"
    elif raw_finish == "length":
        stop = "max_tokens"
    else:
        stop = "end"

    raw_usage_obj = data.get("usage")
    raw_usage: dict[str, Any] = raw_usage_obj if isinstance(raw_usage_obj, dict) else {}
    return LLMResponse(
        blocks=blocks,
        stop=stop,
        usage=Usage(
            input_tokens=int(raw_usage.get("prompt_tokens", 0)),
            output_tokens=int(raw_usage.get("completion_tokens", 0)),
        ),
    )


class OpenAIProvider:
    """OpenAI-compatible /chat/completions provider."""

    name = "openai"

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str,
        client: httpx.AsyncClient,
    ) -> None:
        self._api_key = api_key
        self.model = model
        self._base_url = base_url.rstrip("/")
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
            "max_completion_tokens": max_tokens,
            "messages": _encode_messages(system, messages),
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in tools
            ]
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "content-type": "application/json",
        }
        url = f"{self._base_url}/chat/completions"
        try:
            resp = await self._client.post(url, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMError(f"OpenAI timeout: {exc}", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise LLMError(f"OpenAI network error: {exc}", retryable=True) from exc

        if resp.status_code >= 400:
            raise_for_llm_status(resp.status_code, resp.text, resp.headers.get("retry-after"))

        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMError(f"Invalid JSON from OpenAI: {exc}", retryable=True) from exc
        if not isinstance(data, dict):
            raise LLMError("Unexpected non-object response from OpenAI", retryable=True)
        return _decode_response(data)
