"""Scripted stand-in for the Anthropic client. Each step is a callable that receives the exact messages
the engine would send and returns the next model turn, so tests can read real tool results (product
ids) and also assert on what was sent (static system, replayed thinking blocks, wrapped shopper text)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

from app.ai.llm import LlmTurn

Step = Callable[[list[dict[str, Any]]], LlmTurn]

THINKING = {"type": "thinking", "thinking": "", "signature": "sig-opaque-123"}


def tool(name: str, inp: dict[str, Any], tid: str | None = None) -> dict[str, Any]:
    return {"type": "tool_use", "id": tid or f"toolu_{uuid.uuid4().hex[:12]}", "name": name, "input": inp}


def turn(*blocks: dict[str, Any], stop: str | None = None) -> LlmTurn:
    content = [THINKING, *blocks]
    if stop is None:
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
    return LlmTurn(content=content, stop_reason=stop, model="claude-opus-5-5", input_tokens=100, output_tokens=20)


def text(t: str) -> dict[str, Any]:
    return {"type": "text", "text": t}


def results(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Parsed tool_result payloads from the last user message."""
    last = messages[-1]
    assert last["role"] == "user"
    return [json.loads(b["content"]) if b["content"].startswith("{") else {"raw": b["content"]}
            for b in last["content"] if b.get("type") == "tool_result"]


def search_args(query: str, **kw: Any) -> dict[str, Any]:
    base = {"query": query, "department": "any", "max_unit_price": None, "brand_tier": "any",
            "include_out_of_stock": False, "limit": 5}
    return {**base, **kw}


def propose_args(items: list[dict[str, Any]], unmet: list[dict[str, Any]] | None = None,
                 budget: float | None = None) -> dict[str, Any]:
    return {"summary": "Here is your list.",
            "requirement": {"need": "test need", "days": 7, "household_size": 2, "budget": budget,
                            "diet_tags": [], "use_case": None},
            "items": [{"why": "fits", "substitute_ids": [], **i} for i in items],
            "unmet_needs": unmet or []}


class ScriptedLlm:
    model = "claude-opus-5-5"

    def __init__(self, steps: list[Step | LlmTurn]) -> None:
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    async def create(self, *, system: list[dict[str, Any]], tools: list[dict[str, Any]],
                     messages: list[dict[str, Any]]) -> LlmTurn:
        snapshot = json.loads(json.dumps(messages))
        self.calls.append({"system": system, "tools": tools, "messages": snapshot})
        if not self.steps:
            return turn(text("(script finished)"))
        step = self.steps.pop(0)
        return step(snapshot) if callable(step) else step
