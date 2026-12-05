"""The assistant's manual tool-use loop.

One shopper message = one "turn": up to `ai_max_iterations` model calls; tool calls are executed by
ToolExecutor and their results go back in ONE user message. A turn ends when the model stops calling
tools, asks a follow-up (ask_followup pauses the turn until the shopper answers), refuses, or hits a
limit. The exact transcript is stored encrypted and replayed append-only (thinking blocks unchanged,
static system + tools, so the prompt cache and preserved thinking both hold).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import date
from typing import Any
from uuid import UUID

import asyncpg

from app.ai.context import load_context
from app.ai.embeddings import EmbeddingProvider
from app.ai.guards import guard_prices, numbers_in
from app.ai.llm import LlmClient, LlmError
from app.ai.prompts import session_context, system_blocks, wrap_shopper_text
from app.ai.sanitize import clean_text, jsonable, redact_obj, redact_pii
from app.ai.tools.executor import ToolExecutor
from app.ai.tools.schemas import tool_definitions
from app.core.config import Settings
from app.core.crypto import FieldCipher
from app.core.db import tenant_tx

NOTICES = {
    "refusal": {"en": "Sorry, I can't help with that request. I can help you find products in this store.",
                "bn": "দুঃখিত, এই অনুরোধে সাহায্য করতে পারছি না। দোকানের পণ্য খুঁজতে সাহায্য করতে পারি।"},
    "unavailable": {"en": "The assistant is busy right now. Please try again in a moment.",
                    "bn": "সহকারী এখন ব্যস্ত। একটু পরে আবার চেষ্টা করুন।"},
    "iteration_limit": {"en": "I couldn't finish that. Could you make the request a little more specific?",
                        "bn": "শেষ করতে পারিনি। অনুরোধটি একটু নির্দিষ্ট করে বলবেন?"},
    "too_long": {"en": "That answer got too long. Could you narrow the request?",
                 "bn": "উত্তরটি অনেক বড় হয়ে গেছে। অনুরোধটি একটু ছোট করবেন?"},
    "price_redacted": {"en": "Some prices were removed from the text; the list shows the verified prices.",
                       "bn": "লেখা থেকে কিছু দাম সরানো হয়েছে; তালিকায় যাচাই করা দাম আছে।"},
}


def notice(code: str, locale: str) -> dict[str, Any]:
    msgs = NOTICES[code]
    return {"type": "notice", "code": code, "message": msgs.get(locale, msgs["en"])}


class AssistantEngine:
    def __init__(self, *, pool: asyncpg.Pool, cipher: FieldCipher, llm: LlmClient,
                 embedder: EmbeddingProvider, settings: Settings) -> None:
        self.pool, self.cipher, self.llm, self.embedder, self.settings = pool, cipher, llm, embedder, settings

    # ------------------------------------------------------------------ storage
    def _enc(self, rid: UUID, purpose: str, obj: Any) -> bytes:
        return self.cipher.encrypt(json.dumps(obj, ensure_ascii=False), retailer_id=rid, purpose=purpose)

    def _dec(self, rid: UUID, purpose: str, blob: bytes) -> Any:
        return json.loads(self.cipher.decrypt(blob, retailer_id=rid, purpose=purpose))

    async def _history(self, conn: asyncpg.Connection, rid: UUID, sid: UUID) -> list[dict[str, Any]]:
        rows = await conn.fetch(
            """SELECT role, content_enc FROM ai_messages
               WHERE retailer_id = $1 AND session_id = $2 AND role IN ('user', 'assistant') ORDER BY id""",
            rid, sid,
        )
        return [{"role": r["role"], "content": self._dec(rid, "ai.transcript", r["content_enc"])} for r in rows]

    async def _allowed_prices(self, rid: UUID, sid: UUID, msgs: list[dict[str, Any]]) -> set[float]:
        async with tenant_tx(self.pool, rid) as conn:
            rows = await conn.fetch(
                """SELECT DISTINCT (jsonb_array_elements_text(result_summary->'prices'))::numeric AS v
                   FROM ai_tool_calls WHERE retailer_id = $1 AND session_id = $2 AND result_summary ? 'prices'""",
                rid, sid,
            )
        allowed = {float(r["v"]) for r in rows}
        for m in msgs:  # amounts the shopper stated themselves (e.g. a budget)
            if m["role"] != "user":
                continue
            for b in m["content"]:
                txt = b.get("text") if b.get("type") == "text" else b.get("content")
                if isinstance(txt, str) and txt.startswith(("<shopper_message>", "<shopper_answer>")):
                    allowed |= numbers_in(txt)
        return allowed

    # ------------------------------------------------------------------ the turn
    async def run_turn(self, session: dict[str, Any], text: str) -> AsyncIterator[dict[str, Any]]:
        rid, sid = session["retailer_id"], session["id"]
        async with tenant_tx(self.pool, rid) as conn:
            ctx = await load_context(conn, session)
            history = await self._history(conn, rid, sid)
            store = await conn.fetchval("SELECT name FROM branches WHERE retailer_id = $1 AND id = $2",
                                        rid, session["branch_id"])
        pending = self._dec(rid, "ai.pending", session["pending_enc"]) if session.get("pending_enc") else None
        locale = ctx.locale
        shopper_text = clean_text(text, 1000)
        if pending:
            blocks = [*pending["results"], {"type": "tool_result", "tool_use_id": pending["followup_id"],
                                            "content": wrap_shopper_text(shopper_text, "shopper_answer")}]
        else:
            blocks = []
            if not history:
                blocks.append({"type": "text", "text": session_context(
                    locale=locale, channel=session["channel"], store=clean_text(store, 80),
                    mode=session["mode"], today=date.today())})
            blocks.append({"type": "text", "text": wrap_shopper_text(shopper_text)})
        new_msgs: list[dict[str, Any]] = [{"role": "user", "content": blocks}]
        events: list[dict[str, Any]] = [{"type": "user", "text": redact_pii(shopper_text)}]
        executor = ToolExecutor(self.pool, self.embedder, ctx)
        tok_in = tok_out = 0
        served_model = self.llm.model
        new_pending: dict[str, Any] | None = None
        keep_pending = False
        commit_msgs = True

        for _ in range(self.settings.ai_max_iterations):
            try:
                turn = await self.llm.create(system=system_blocks(), tools=tool_definitions(),
                                             messages=history + new_msgs)
            except LlmError:
                ev = notice("unavailable", locale)
                yield ev
                events.append(ev)
                commit_msgs, keep_pending = False, True   # the shopper can simply resend
                break
            tok_in += turn.input_tokens
            tok_out += turn.output_tokens
            served_model = turn.model
            if turn.stop_reason == "refusal":
                # Discard any partial output and this turn's messages; never replay a refused turn.
                ev = {**notice("refusal", locale), "category": turn.refusal_category}
                yield ev
                events.append(ev)
                commit_msgs, keep_pending = False, True
                break
            if turn.stop_reason == "max_tokens":
                ev = notice("too_long", locale)
                yield ev
                events.append(ev)
                break  # the truncated assistant message is not appended
            new_msgs.append({"role": "assistant", "content": turn.content})
            texts = [b["text"] for b in turn.content if b.get("type") == "text" and str(b.get("text", "")).strip()]
            if texts:
                allowed = await self._allowed_prices(rid, sid, history + new_msgs)
                guarded, redactions = guard_prices("\n\n".join(texts), allowed, locale)
                ev = {"type": "text", "text": guarded}
                yield ev
                events.append(ev)
                if redactions:
                    n = notice("price_redacted", locale)
                    yield n
                    events.append(n)
            tool_uses = [b for b in turn.content if b.get("type") == "tool_use"]
            if not tool_uses:
                break
            results: list[dict[str, Any]] = []
            followup: tuple[str, dict[str, Any]] | None = None
            for tu in tool_uses:
                yield {"type": "tool", "name": tu["name"]}
                if tu["name"] == "ask_followup" and followup is not None:
                    out = await executor.reject(tu["name"], tu["id"], tu.get("input"),
                                                "ask one question at a time; wait for the answer")
                else:
                    out = await executor.run(tu["name"], tu["id"], tu.get("input"))
                if out.pause and out.event is not None:
                    followup = (tu["id"], out.event)
                    continue
                if out.event is not None:
                    yield out.event
                    events.append(out.event)
                results.append(out.as_block(tu["id"]))
            if followup is not None:
                new_pending = {"followup_id": followup[0], "results": results}
                yield followup[1]
                events.append(followup[1])
                break
            new_msgs.append({"role": "user", "content": results})
        else:
            ev = notice("iteration_limit", locale)
            yield ev
            events.append(ev)

        async with tenant_tx(self.pool, rid) as conn:
            if commit_msgs:
                await conn.executemany(
                    """INSERT INTO ai_messages (retailer_id, session_id, role, content, content_enc)
                       VALUES ($1, $2, $3, $4, $5)""",
                    [(rid, sid, m["role"], jsonable(redact_obj(m["content"])), self._enc(rid, "ai.transcript",
                                                                                     m["content"]))
                     for m in new_msgs],
                )
            await conn.executemany(
                "INSERT INTO ai_messages (retailer_id, session_id, role, content) VALUES ($1, $2, 'event', $3)",
                [(rid, sid, jsonable(redact_obj(e))) for e in events],
            )
            if keep_pending:
                pending_enc = session.get("pending_enc")
            else:
                pending_enc = self._enc(rid, "ai.pending", new_pending) if new_pending else None
            followups = await conn.fetchval(
                """UPDATE ai_sessions SET pending_enc = $3, turns = turns + 1, model = $4,
                          input_tokens = input_tokens + $5, output_tokens = output_tokens + $6
                   WHERE retailer_id = $1 AND id = $2 RETURNING followups_asked""",
                rid, sid, pending_enc, served_model, tok_in, tok_out,
            )
        yield {"type": "done", "session_id": str(sid), "followups_asked": followups,
               "awaiting_answer": bool(new_pending) or (keep_pending and bool(pending))}
