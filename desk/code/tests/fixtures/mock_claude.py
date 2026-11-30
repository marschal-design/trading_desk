"""MockClaudeClient — mocks claude_agent_sdk for tests.

Doctrine §11.6: CI never hits real Claude CLI. Use this mock.
Mock target: claude_agent_sdk.AsyncClient.query (and sync wrapper).

Pattern: feed expected responses (or exceptions) in order.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any


class MockClaudeResponse:
    """Wraps a single response payload + optional metadata."""

    def __init__(
        self,
        text: str = "",
        *,
        usage: dict[str, int] | None = None,
        model: str = "claude-sonnet-4-6",
    ) -> None:
        self.text = text
        self.usage = usage or {"input_tokens": 0, "output_tokens": 0}
        self.model = model


class MockClaudeClient:
    """Drop-in for claude_agent_sdk.AsyncClient in tests.

    Usage:
        responses = [
            MockClaudeResponse(text='{"recommendation": "hold"}'),
            MockClaudeResponse(text='{"recommendation": "close"}'),
        ]
        client = MockClaudeClient(responses)
        result = await client.query(prompt="...", options={...})
    """

    def __init__(self, responses: list[MockClaudeResponse | Exception]) -> None:
        self._responses = list(responses)
        self.call_count = 0
        self.calls: list[dict[str, Any]] = []

    async def query(
        self,
        prompt: str,
        options: dict[str, Any] | None = None,
    ) -> AsyncIterator[MockClaudeResponse]:
        """Async generator that yields the next pre-staged response.

        If we run out of staged responses, raises IndexError (test wrote
        too few). If the staged item is an Exception, it's raised here
        — useful for testing failure paths.
        """
        self.calls.append({"prompt": prompt, "options": options or {}})
        if self.call_count >= len(self._responses):
            raise IndexError(
                f"MockClaudeClient ran out of staged responses (call {self.call_count + 1})"
            )
        nxt = self._responses[self.call_count]
        self.call_count += 1
        if isinstance(nxt, Exception):
            raise nxt
        yield nxt

    def query_sync(
        self,
        prompt: str,
        options: dict[str, Any] | None = None,
    ) -> MockClaudeResponse:
        """Synchronous wrapper for tests of Pattern A code paths."""

        async def _drain() -> MockClaudeResponse:
            async for resp in self.query(prompt, options):
                return resp
            raise RuntimeError("MockClaudeClient yielded nothing")

        return asyncio.run(_drain())

    # Test helpers
    def reset(self) -> None:
        self.call_count = 0
        self.calls.clear()
