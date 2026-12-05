"""Assistant API. A message returns Server-Sent Events (Accept: text/event-stream, default) or, for
simple clients and tests, one JSON array of the same events (Accept: application/json).

Events: tool (progress), text, followup, constraints, proposal, list_updated, notice, done, error.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.ai.context import load_context, primary_household
from app.ai.engine import AssistantEngine
from app.ai.sanitize import jsonable
from app.ai.tools.schemas import AllergenCode, DietTag
from app.core.audit import audit_principal
from app.core.db import tenant_tx
from app.core.deps import (
    Services,
    ensure_branch_access,
    get_principal,
    get_services,
    require_shopper,
    require_staff,
    tenant_db,
)
from app.core.errors import AppError, forbidden, not_found, rate_limited
from app.core.ratelimit import Limit
from app.core.security import Principal
from app.modules.catalogue.service import ensure_branch
from app.modules.lists.service import NewItem, add_items

router = APIRouter(tags=["assistant"])
LOCK_S = 180


class SessionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    branch_id: UUID
    locale: Literal["bn", "en"] | None = None
    mode: Literal["smart_list", "browse", "budget"] = "smart_list"


class StaffConstraints(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allergens: list[AllergenCode] = Field(default=[], max_length=10)
    diet_tags: list[DietTag] = Field(default=[], max_length=6)
    avoid_terms: list[str] = Field(default=[], max_length=10)
    age_verified: bool = False


class StaffSessionIn(SessionIn):
    constraints: StaffConstraints = StaffConstraints()


class SessionOut(BaseModel):
    session_id: UUID
    locale: str
    mode: str
    max_followups: int = 4


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=1000)


class AcceptIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_ids: list[UUID] | None = Field(default=None, max_length=40)   # subset; None = all items
    substitutions: dict[UUID, UUID] = Field(default={}, max_length=40)    # item -> chosen substitute


async def _ai_enabled(conn: asyncpg.Connection, rid: UUID) -> tuple[bool, str]:
    row = await conn.fetchrow("SELECT settings, default_locale FROM retailers WHERE id = $1", rid)
    settings = (row["settings"] if row else None) or {}
    return bool((settings.get("ai") or {}).get("enabled", False)), (row["default_locale"] if row else "bn")


async def _create(conn: asyncpg.Connection, svc: Services, p: Principal, body: SessionIn, *, channel: str,
                  constraints: dict[str, Any]) -> SessionOut:
    await ensure_branch(conn, p.retailer_id, body.branch_id)
    enabled, default_locale = await _ai_enabled(conn, p.retailer_id)
    if not enabled:
        raise AppError(403, "ai_disabled", "the assistant is turned off for this store")
    locale = body.locale or default_locale
    shopper = p.sub if channel == "app" else None
    household = await primary_household(conn, p.retailer_id, p.sub) if shopper else None
    sid = await conn.fetchval(
        """INSERT INTO ai_sessions (retailer_id, shopper_id, staff_user_id, branch_id, household_id, channel,
                                    locale, mode, model, constraints)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) RETURNING id""",
        p.retailer_id, shopper, None if shopper else p.sub, body.branch_id, household, channel, locale,
        body.mode, svc.settings.ai_model, constraints,
    )
    return SessionOut(session_id=sid, locale=locale, mode=body.mode)


@router.post("/v1/assistant/sessions", response_model=SessionOut, status_code=201)
async def create_session(
    body: SessionIn, p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> SessionOut:
    return await _create(conn, svc, p, body, channel="app", constraints={})


@router.post("/v1/admin/assistant/sessions", response_model=SessionOut, status_code=201)
async def create_staff_session(
    body: StaffSessionIn, p: Principal = Depends(require_staff("staff")),
    conn: asyncpg.Connection = Depends(tenant_db), svc: Services = Depends(get_services),
) -> SessionOut:
    """Staff-assist mode: staff help a walk-in customer; constraints entered by staff are hard filters."""
    ensure_branch_access(p, body.branch_id)
    out = await _create(conn, svc, p, body, channel="staff_assist",
                        constraints=jsonable(body.constraints.model_dump()))
    await audit_principal(conn, p, "assistant.staff_session", entity_type="ai_session", entity_id=out.session_id,
                          metadata={"age_verified": body.constraints.age_verified})
    return out


async def _session_for(conn: asyncpg.Connection, p: Principal, sid: UUID) -> dict[str, Any]:
    row = await conn.fetchrow("SELECT * FROM ai_sessions WHERE retailer_id = $1 AND id = $2", p.retailer_id, sid)
    if row is None:
        raise not_found("session")
    s = dict(row)
    if p.typ == "shopper":
        if s["shopper_id"] != p.sub:
            raise not_found("session")   # do not reveal other shoppers' sessions exist
    elif not p.is_staff:
        raise forbidden()
    elif s["channel"] != "staff_assist":
        raise not_found("session")   # shoppers' own conversations are never visible to staff
    elif s["staff_user_id"] != p.sub and not (p.has_role("manager") and p.can_access_branch(s["branch_id"])):
        raise not_found("session")
    return s


def _sse(ev: dict[str, Any]) -> str:
    return f"event: {ev['type']}\ndata: {json.dumps(jsonable(ev), ensure_ascii=False)}\n\n"


@router.post("/v1/assistant/sessions/{session_id}/messages")
async def post_message(
    session_id: UUID, body: MessageIn, request: Request, p: Principal = Depends(get_principal),
    svc: Services = Depends(get_services),
) -> Any:
    if svc.llm is None:
        raise AppError(503, "ai_unavailable", "the assistant is not configured")
    async with tenant_tx(svc.pool, p.retailer_id) as conn:
        session = await _session_for(conn, p, session_id)
        enabled, _ = await _ai_enabled(conn, p.retailer_id)
    if not enabled:
        raise AppError(403, "ai_disabled", "the assistant is turned off for this store")
    if session["status"] != "open":
        raise AppError(409, "session_closed", "this conversation has ended; start a new one")
    if session["turns"] >= svc.settings.ai_turns_per_session:
        raise AppError(409, "session_limit", "this conversation is long; please start a new one")
    ok, retry = await svc.limiter.check_all(
        [Limit(f"ai:{p.retailer_id}:{p.sub}", svc.settings.ai_messages_per_hour, 3600)])
    if not ok:
        raise rate_limited(retry)
    lock_key = f"ai:lock:{session_id}"
    if not await svc.redis.set(lock_key, "1", nx=True, ex=LOCK_S):
        raise AppError(409, "turn_in_progress", "the assistant is still answering the previous message")
    engine = AssistantEngine(pool=svc.pool, cipher=svc.cipher, llm=svc.llm, embedder=svc.embedder,
                             settings=svc.settings)

    async def events() -> AsyncIterator[dict[str, Any]]:
        try:
            async for ev in engine.run_turn(session, body.text):
                yield ev
        finally:
            await svc.redis.delete(lock_key)

    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse([jsonable(ev) async for ev in events()])

    async def stream() -> AsyncIterator[str]:
        async for ev in events():
            yield _sse(ev)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.get("/v1/assistant/sessions/{session_id}")
async def get_session(
    session_id: UUID, p: Principal = Depends(get_principal), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    s = await _session_for(conn, p, session_id)
    events = await conn.fetch(
        "SELECT content FROM ai_messages WHERE retailer_id = $1 AND session_id = $2 AND role = 'event' ORDER BY id",
        p.retailer_id, session_id,
    )
    out: dict[str, Any] = jsonable({
        "session_id": s["id"], "status": s["status"], "channel": s["channel"], "locale": s["locale"],
        "mode": s["mode"], "followups_asked": s["followups_asked"], "awaiting_answer": s["pending_enc"] is not None,
        "requirement": s["requirement"], "last_proposal": s["last_proposal"],
        "events": [e["content"] for e in events],
    })
    return out


@router.post("/v1/assistant/sessions/{session_id}/end")
async def end_session(
    session_id: UUID, p: Principal = Depends(get_principal), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, str]:
    await _session_for(conn, p, session_id)
    await conn.execute(
        "UPDATE ai_sessions SET status = 'completed', ended_at = now(), pending_enc = NULL "
        "WHERE retailer_id = $1 AND id = $2 AND status = 'open'",
        p.retailer_id, session_id,
    )
    return {"status": "completed"}


@router.post("/v1/assistant/sessions/{session_id}/proposal/accept")
async def accept_proposal(
    session_id: UUID, body: AcceptIn, p: Principal = Depends(require_shopper),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    """Add the (server-hydrated) proposal to the shopper's list. Every item is re-validated."""
    s = await _session_for(conn, p, session_id)
    proposal = s["last_proposal"] or {}
    items = {UUID(i["product_id"]): i for i in proposal.get("items", [])}
    if not items:
        raise AppError(409, "no_proposal", "there is no proposal to accept")
    chosen = body.product_ids if body.product_ids is not None else list(items)
    new: list[NewItem] = []
    for pid in chosen:
        it = items.get(pid)
        if it is None:
            raise AppError(422, "not_in_proposal", "product is not part of the proposal")
        target = pid
        sub = body.substitutions.get(pid)
        if sub is not None:
            if sub not in {UUID(x["product_id"]) for x in it.get("substitutes", [])}:
                raise AppError(422, "invalid_substitute", "substitute was not offered for this item")
            target = sub
        new.append(NewItem(target, float(it["quantity"]), it.get("why") or ""))
    ctx = await load_context(conn, s)
    res = await add_items(conn, ctx, new, source="ai", ai_session_id=session_id)
    shopper = p.sub if ctx.personalization else None
    await conn.executemany(
        """INSERT INTO recommendation_events (retailer_id, shopper_id, product_id, event, surface, is_promoted,
                                              model_version)
           VALUES ($1, $2, $3, 'add', 'assistant', $4, 'assistant-v1')""",
        [(p.retailer_id, shopper, UUID(a["product_id"]),
          bool(items.get(UUID(a["product_id"]), {}).get("promoted", False))) for a in res["added"]],
    )
    return res
