"""LLM port + Anthropic adapter. The engine works on plain JSON content blocks, so the transcript can be
stored and replayed exactly (thinking blocks must go back unchanged) and tests can use a scripted fake."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from app.core.config import Settings


@dataclass
class LlmTurn:
    content: list[dict[str, Any]]
    stop_reason: str | None
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    refusal_category: str | None = None


class LlmError(Exception):
    """Upstream failure after SDK retries (network, 5xx, rate limit, bad request)."""


class LlmClient(Protocol):
    model: str

    async def create(
        self, *, system: list[dict[str, Any]], tools: list[dict[str, Any]], messages: list[dict[str, Any]]
    ) -> LlmTurn: ...


class AnthropicLlm:
    """Claude via the Messages API.

    - adaptive thinking (always on for Opus 5.5) with explicit effort; max_tokens leaves room for thinking
    - tool_choice auto + strict tools (forced tool_choice is rejected on this model)
    - prompt caching: explicit breakpoint on the static system block (tools + system) and top-level
      automatic caching for the growing conversation
    - server-side refusal fallbacks (beta) so a safety-classifier false positive is not an outage
    """

    FALLBACK_BETA = "server-side-fallback-2026-07-01"

    def __init__(self, settings: Settings) -> None:
        from anthropic import AsyncAnthropic

        key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else None
        self._client = AsyncAnthropic(api_key=key, timeout=settings.ai_request_timeout_s, max_retries=2)
        self.model = settings.ai_model
        self._effort = settings.ai_effort
        self._max_tokens = settings.ai_max_tokens
        self._fallbacks = settings.ai_refusal_fallbacks

    async def create(
        self, *, system: list[dict[str, Any]], tools: list[dict[str, Any]], messages: list[dict[str, Any]]
    ) -> LlmTurn:
        import anthropic

        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self._max_tokens,
            "system": system,
            "tools": tools,
            "tool_choice": {"type": "auto"},
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self._effort},
            "cache_control": {"type": "ephemeral"},
            "messages": messages,
        }
        try:
            if self._fallbacks:
                resp: Any = await self._client.beta.messages.create(
                    betas=[self.FALLBACK_BETA], fallbacks="default", **kwargs)
            else:
                resp = await self._client.messages.create(**kwargs)
        except anthropic.APIError as exc:
            raise LlmError(type(exc).__name__) from exc
        except TypeError as exc:  # SDK: "Could not resolve authentication method" (no key configured)
            raise LlmError("auth_not_configured") from exc
        u = resp.usage
        input_tokens = (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0) + (
            getattr(u, "cache_creation_input_tokens", 0) or 0)
        category = None
        if resp.stop_reason == "refusal" and getattr(resp, "stop_details", None) is not None:
            category = getattr(resp.stop_details, "category", None)
        return LlmTurn(
            content=[b.to_dict(mode="json") for b in resp.content],
            stop_reason=resp.stop_reason,
            model=resp.model,
            input_tokens=input_tokens,
            output_tokens=u.output_tokens or 0,
            refusal_category=category,
        )
