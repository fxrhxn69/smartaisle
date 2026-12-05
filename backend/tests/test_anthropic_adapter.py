"""The real Anthropic adapter against a mocked HTTP transport (no network, no cost): verifies the exact
request shape (model, adaptive thinking, effort, strict tools, caching, refusal fallbacks) and that
response blocks round-trip to replayable JSON (thinking signature kept)."""

from __future__ import annotations

import base64
import json
from typing import Any

import anthropic
import httpx2
import pytest

from app.ai.llm import AnthropicLlm, LlmError
from app.ai.prompts import system_blocks
from app.ai.tools.schemas import tool_definitions
from app.core.config import Settings


def _settings(**kw: Any) -> Settings:
    return Settings(env="test", jwt_secret="j" * 40, hmac_pepper="p" * 40,
                    field_keys="k1:" + base64.b64encode(b"" * 32).decode(), anthropic_api_key="sk-test-not-real", **kw)


def _llm(handler: Any, **kw: Any) -> AnthropicLlm:
    llm = AnthropicLlm(_settings(**kw))
    llm._client = anthropic.AsyncAnthropic(
        api_key="sk-test-not-real", max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)))
    return llm


RESPONSE = {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
    "content": [
        {"type": "thinking", "thinking": "", "signature": "EqQBsig"},
        {"type": "tool_use", "id": "toolu_1", "name": "search_products",
         "input": {"query": "rice", "department": "grocery", "max_unit_price": None, "brand_tier": "any",
                   "include_out_of_stock": False, "limit": 5}},
    ],
    "stop_reason": "tool_use", "stop_sequence": None,
    "usage": {"input_tokens": 10, "output_tokens": 30, "cache_read_input_tokens": 2000,
              "cache_creation_input_tokens": 0},
}


async def test_request_shape_and_block_roundtrip() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(req.url)
        seen["beta"] = req.headers.get("anthropic-beta", "")
        seen["body"] = json.loads(req.content)
        return httpx2.Response(200, json=RESPONSE)

    llm = _llm(handler)
    msgs = [{"role": "user", "content": [{"type": "text", "text": "<shopper_message>rice</shopper_message>"}]}]
    out = await llm.create(system=system_blocks(), tools=tool_definitions(), messages=msgs)
    body = seen["body"]
    assert body["model"] == "claude-opus-5-5"
    assert body["thinking"] == {"type": "adaptive"} and body["output_config"] == {"effort": "medium"}
    assert body["tool_choice"] == {"type": "auto"} and all(t["strict"] for t in body["tools"])
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in seen["beta"]
    assert "temperature" not in body and "budget_tokens" not in json.dumps(body["thinking"])
    assert out.stop_reason == "tool_use" and out.input_tokens == 2010 and out.output_tokens == 30
    assert out.content[0] == {"type": "thinking", "thinking": "", "signature": "EqQBsig"}
    assert out.content[1]["input"]["query"] == "rice"


async def test_refusal_and_errors_are_mapped() -> None:
    refusal = {**RESPONSE, "content": [], "stop_reason": "refusal", "stop_details": {"type": "refusal",
               "category": "cyber", "explanation": None}}
    llm = _llm(lambda req: httpx2.Response(200, json=refusal), ai_refusal_fallbacks=False)
    out = await llm.create(system=system_blocks(), tools=tool_definitions(), messages=[])
    assert out.stop_reason == "refusal" and out.refusal_category == "cyber" and out.content == []

    llm = _llm(lambda req: httpx2.Response(529, json={"type": "error", "error": {"type": "overloaded_error",
                                                                                 "message": "busy"}}))
    with pytest.raises(LlmError):
        await llm.create(system=system_blocks(), tools=tool_definitions(), messages=[])
