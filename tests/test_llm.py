"""LLM adapter round-trip tests and Router retry/fallback tests (spec 10 #13, #14)."""

from __future__ import annotations

import json

import httpx
import pytest

from mobius.errors import ContextTooLarge, LLMError
from mobius.llm.anthropic import AnthropicProvider
from mobius.llm.base import merge_roles
from mobius.llm.openai_compat import OpenAIProvider
from mobius.llm.router import Router
from mobius.types import (
    LLMResponse,
    Message,
    TextBlock,
    ToolResultBlock,
    ToolSpec,
    ToolUseBlock,
    Usage,
)
from tests.conftest import ScriptedProvider


def test_merge_roles_orders_tool_results_before_text() -> None:
    msgs = [
        Message(role="user", content=[TextBlock(text="hello")]),
        Message(role="user", content=[ToolResultBlock(tool_use_id="c1", content="ok")]),
        Message(role="assistant", content=[TextBlock(text="a")]),
        Message(role="assistant", content=[TextBlock(text="b")]),
    ]
    merged = merge_roles(msgs)
    assert len(merged) == 2
    assert isinstance(merged[0].content[0], ToolResultBlock)
    assert isinstance(merged[0].content[1], TextBlock)
    assert len(merged[1].content) == 2


async def test_router_429_retries_then_succeeds() -> None:
    ok_resp = LLMResponse(
        blocks=[TextBlock(text="ok")],
        stop="end",
        usage=Usage(input_tokens=5, output_tokens=2),
    )
    primary = ScriptedProvider([LLMError("rate limited", retryable=True, status_code=429), ok_resp])
    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    router = Router(primary, sleep_fn=fake_sleep)
    res = await router.complete("sys", [], [], 100)
    assert res == ok_resp
    assert len(primary.calls) == 2
    assert len(sleeps) == 1


async def test_router_400_does_not_retry() -> None:
    primary = ScriptedProvider([LLMError("bad request", retryable=False, status_code=400)])
    fallback = ScriptedProvider([])
    router = Router(primary, fallback=fallback)
    with pytest.raises(LLMError) as exc_info:
        await router.complete("sys", [], [], 100)
    assert exc_info.value.retryable is False
    assert len(primary.calls) == 1
    assert len(fallback.calls) == 0


async def test_router_primary_down_uses_fallback() -> None:
    err = LLMError("server down", retryable=True, status_code=503)
    primary = ScriptedProvider([err, err, err])
    fb_resp = LLMResponse(
        blocks=[TextBlock(text="from fallback")],
        stop="end",
        usage=Usage(input_tokens=3, output_tokens=3),
    )
    fallback = ScriptedProvider([fb_resp], name="fallback", model="fb-model")

    async def no_sleep(_s: float) -> None:
        return None

    router = Router(primary, fallback=fallback, sleep_fn=no_sleep)
    res = await router.complete("sys", [], [], 100)
    assert res == fb_resp
    assert len(primary.calls) == 3
    assert len(fallback.calls) == 1
    assert router.model == "fb-model"


async def test_anthropic_adapter_round_trip() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "text", "text": "thinking"},
                    {
                        "type": "tool_use",
                        "id": "tu_1",
                        "name": "fs_read",
                        "input": {"path": "a.txt"},
                    },
                ],
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 5,
                    "output_tokens": 30,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AnthropicProvider("sk-ant-key", "claude-sonnet", client)
        resp = await provider.complete(
            "sys",
            [Message(role="user", content=[TextBlock(text="read file")])],
            [ToolSpec(name="fs_read", description="read", input_schema={"type": "object"})],
            1024,
        )
    assert resp.stop == "tool_use"
    assert resp.usage.input_tokens == 125
    assert resp.usage.output_tokens == 30
    assert isinstance(resp.blocks[1], ToolUseBlock) and resp.blocks[1].id == "tu_1"
    body = captured["body"]
    assert isinstance(body, dict) and "tools" in body


async def test_openai_adapter_round_trip_and_invalid_json() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "fs_read", "arguments": "{bad json"},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12},
            },
        )

    msgs = [
        Message(role="assistant", content=[ToolUseBlock(id="prev", name="t", input={"x": 1})]),
        Message(
            role="user",
            content=[ToolResultBlock(tool_use_id="prev", content="boom", is_error=True)],
        ),
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAIProvider("sk-openai", "gpt-test", "https://api.example.com/v1", client)
        resp = await provider.complete("sys", msgs, [], 512)

    assert resp.stop == "tool_use"
    assert resp.usage.input_tokens == 40
    assert isinstance(resp.blocks[0], ToolUseBlock)
    assert resp.blocks[0].input == {"_invalid_json": "{bad json"}
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["max_completion_tokens"] == 512
    assert body["messages"][2]["content"] == "ERROR: boom"


async def test_context_too_large_mapping() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"error": {"message": "prompt is too long for context length"}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AnthropicProvider("sk-ant-key", "claude-sonnet", client)
        with pytest.raises(ContextTooLarge):
            await provider.complete("sys", [], [], 100)
