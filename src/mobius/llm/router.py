"""Retry and fallback LLM router (300s timeout, backoff 2/4/8s + jitter)."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable

from mobius.errors import ContextTooLarge, LLMError
from mobius.llm.base import LLMProvider
from mobius.types import LLMResponse, Message, ToolSpec

DEFAULT_TIMEOUT_S = 300.0
DEFAULT_BACKOFF_S: tuple[float, ...] = (2.0, 4.0, 8.0)


class Router:
    """Routes LLM calls to primary provider with retries and optional fallback."""

    def __init__(
        self,
        primary: LLMProvider,
        fallback: LLMProvider | None = None,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        backoff_s: tuple[float, ...] = DEFAULT_BACKOFF_S,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self._timeout_s = timeout_s
        self._backoff_s = backoff_s
        self._sleep = sleep_fn
        self.last_model: str = getattr(primary, "model", primary.name)

    @property
    def model(self) -> str:
        return self.last_model

    async def _try_provider(
        self,
        provider: LLMProvider,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> LLMResponse:
        max_attempts = len(self._backoff_s)
        last_exc: LLMError | None = None
        for attempt in range(max_attempts):
            try:
                resp = await asyncio.wait_for(
                    provider.complete(system, messages, tools, max_tokens),
                    timeout=self._timeout_s,
                )
                self.last_model = getattr(provider, "model", provider.name)
                return resp
            except ContextTooLarge:
                raise
            except TimeoutError as exc:
                last_exc = LLMError(
                    f"{provider.name} timed out after {self._timeout_s}s", retryable=True
                )
                last_exc.__cause__ = exc
            except LLMError as exc:
                if not exc.retryable:
                    raise
                last_exc = exc

            if attempt < max_attempts - 1:
                base = self._backoff_s[attempt]
                jitter = random.uniform(0.0, base * 0.25)  # noqa: S311
                delay = max(last_exc.retry_after or 0.0, base + jitter)
                await self._sleep(delay)

        assert last_exc is not None
        raise last_exc

    async def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> LLMResponse:
        """Complete with retry on retryable errors and fallback when primary exhausts retries."""
        try:
            return await self._try_provider(self.primary, system, messages, tools, max_tokens)
        except ContextTooLarge:
            raise
        except LLMError as exc:
            if not exc.retryable or self.fallback is None:
                raise
            return await self._try_provider(self.fallback, system, messages, tools, max_tokens)
