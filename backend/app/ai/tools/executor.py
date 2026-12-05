"""Executes model tool calls. The ONLY path from the model to data:

- inputs validated (Pydantic) beyond the strict schema; identity comes from AiContext, never the model
- every call runs in its own short tenant transaction (RLS) and is written to ai_tool_calls with a
  PII-redacted input, a small result summary and the product ids returned (the grounding set)
- outputs are minimal and sanitized; cost prices and raw stock counts never leave the database
"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import asyncpg
from pydantic import ValidationError

from app.ai.context import AiContext, load_context
from app.ai.embeddings import EmbeddingProvider
from app.ai.quantity import estimate_items
from app.ai.sanitize import clean_text, jsonable, normalize_need, parse_uuid, redact_obj, redact_pii
from app.ai.search import card, fetch_products, hybrid_search, other_branches
from app.ai.substitutes import get_substitutes
from app.ai.tools.schemas import (
    INPUT_MODELS,
    AddIn,
    CheckStockIn,
    ConstraintsIn,
    EstimateIn,
    FollowupIn,
    ProposeIn,
    SearchIn,
    SubstitutesIn,
)
from app.core.db import tenant_tx
from app.modules.lists.service import NewItem, add_items

MAX_FOLLOWUPS = 4
GROUNDING_TOOLS = ("search_products", "check_stock", "get_substitutes")
_MONEY_KEYS = {"price", "offer_price", "saving_vs_original", "line_total", "total", "savings", "unit_price_value"}
_NUM_IN_STR = re.compile(r"\d+(?:\.\d+)?")


@dataclass
class ToolOutcome:
    content: dict[str, Any]
    is_error: bool = False
    status: str = "ok"                       # ok | empty | rejected | error
    product_ids: list[UUID] = field(default_factory=list)
    event: dict[str, Any] | None = None      # shown to the shopper
    pause: bool = False                      # ask_followup: end the turn and wait for the answer

    def as_block(self, tool_use_id: str) -> dict[str, Any]:
        block: dict[str, Any] = {
            "type": "tool_result", "tool_use_id": tool_use_id,
            "content": json.dumps(self.content, ensure_ascii=False, separators=(",", ":")),
        }
        if self.is_error:
            block["is_error"] = True
        return block


def _err(message: str, status: str = "rejected") -> ToolOutcome:
    return ToolOutcome({"error": message}, is_error=True, status=status)


def money_values(obj: Any) -> list[float]:
    """Every money amount a tool showed (used to verify prices the model writes in free text)."""
    out: list[float] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in _MONEY_KEYS and isinstance(v, int | float) and not isinstance(v, bool):
                out.append(float(v))
            elif k in ("unit_price", "original_unit_price") and isinstance(v, str):
                out += [float(m) for m in _NUM_IN_STR.findall(v)[:1]]
            else:
                out += money_values(v)
    elif isinstance(obj, list):
        for v in obj:
            out += money_values(v)
    return out


class ToolExecutor:
    def __init__(self, pool: asyncpg.Pool, embedder: EmbeddingProvider, ctx: AiContext) -> None:
        self.pool = pool
        self.embedder = embedder
        self.ctx = ctx

    async def run(self, name: str, tool_use_id: str, raw_input: Any) -> ToolOutcome:
        started = time.perf_counter()
        model = INPUT_MODELS.get(name)
        if model is None:
            outcome = _err(f"unknown tool '{clean_text(name, 40)}'")
            parsed: Any = None
        else:
            try:
                parsed = model.model_validate(raw_input if isinstance(raw_input, dict) else {})
            except ValidationError as exc:
                msgs = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])
                parsed, outcome = None, _err(f"invalid input: {msgs}")
        async with tenant_tx(self.pool, self.ctx.retailer_id) as conn:
            if parsed is not None:
                try:
                    async with conn.transaction():  # savepoint: a failed tool must not lose its audit row
                        outcome = await getattr(self, f"_t_{name}")(conn, parsed)
                except (asyncpg.PostgresError, ValueError) as exc:  # never leak internals to the model
                    outcome = _err("tool failed; try a different request", status="error")
                    outcome.content["code"] = type(exc).__name__
            await self._audit(conn, name, tool_use_id, raw_input, outcome, started)
        return outcome

    async def reject(self, name: str, tool_use_id: str, raw_input: Any, message: str) -> ToolOutcome:
        """Refuse a call without executing it (still audited)."""
        outcome = _err(message)
        async with tenant_tx(self.pool, self.ctx.retailer_id) as conn:
            await self._audit(conn, name, tool_use_id, raw_input, outcome, time.perf_counter())
        return outcome

    async def _audit(self, conn: asyncpg.Connection, name: str, tool_use_id: str, raw_input: Any,
                     outcome: ToolOutcome, started: float) -> None:
        latency = int((time.perf_counter() - started) * 1000)
        summary: dict[str, Any] = {"count": len(outcome.product_ids), "is_error": outcome.is_error}
        prices = sorted(set(money_values(outcome.content)))
        if prices:
            summary["prices"] = prices[:200]
        await conn.execute(
            """INSERT INTO ai_tool_calls (retailer_id, session_id, tool_use_id, tool_name, input,
                                          result_summary, product_ids, status, latency_ms)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)""",
            self.ctx.retailer_id, self.ctx.session_id, clean_text(tool_use_id, 80), clean_text(name, 60),
            jsonable(redact_obj(raw_input if isinstance(raw_input, dict) else {})), summary,
            outcome.product_ids, outcome.status, latency,
        )

    # ------------------------------------------------------------------ grounding helpers
    async def grounded_ids(self, conn: asyncpg.Connection) -> set[UUID]:
        rows = await conn.fetch(
            """SELECT DISTINCT unnest(product_ids) AS pid FROM ai_tool_calls
               WHERE retailer_id = $1 AND session_id = $2 AND tool_name = ANY($3::text[]) AND status = 'ok'""",
            self.ctx.retailer_id, self.ctx.session_id, list(GROUNDING_TOOLS),
        )
        return {r["pid"] for r in rows}

    # ------------------------------------------------------------------ tools
    async def _t_search_products(self, conn: asyncpg.Connection, a: SearchIn) -> ToolOutcome:
        results = await hybrid_search(
            conn, self.ctx, self.embedder, query=a.query,
            department=None if a.department == "any" else a.department, max_unit_price=a.max_unit_price,
            brand_tier=None if a.brand_tier == "any" else a.brand_tier,
            include_out_of_stock=a.include_out_of_stock, limit=a.limit,
        )
        for r in results:
            r.pop("_relevance", None)
        ids = [UUID(r["product_id"]) for r in results]
        if not results:
            return ToolOutcome({"results": [], "note": "No matching products in this store. Tell the shopper "
                                "honestly; do not suggest products that were not returned."}, status="empty")
        return ToolOutcome({"results": results, "count": len(results)}, product_ids=ids)

    async def _t_check_stock(self, conn: asyncpg.Connection, a: CheckStockIn) -> ToolOutcome:
        ids = [u for u in (parse_uuid(x) for x in a.product_ids) if u is not None]
        safe = await fetch_products(conn, self.ctx, ids)
        items: list[dict[str, Any]] = []
        for raw in a.product_ids:
            pid = parse_uuid(raw)
            row = safe.get(pid) if pid else None
            if row is None:
                items.append({"product_id": clean_text(raw, 40), "status": "unavailable",
                              "note": "not available for this household at this store"})
                continue
            c = card(row, self.ctx.locale)
            if c["stock"] != "in":
                c["other_branches_in_stock"] = await other_branches(conn, self.ctx, row["id"])
            items.append(c)
        return ToolOutcome({"items": items}, product_ids=list(safe), status="ok" if safe else "empty")

    async def _t_get_substitutes(self, conn: asyncpg.Connection, a: SubstitutesIn) -> ToolOutcome:
        pid = parse_uuid(a.product_id)
        if pid is None:
            return _err("product_id must be an id returned by a tool")
        res = await get_substitutes(conn, self.ctx, pid, a.purpose, a.limit)
        ids = [UUID(s["product_id"]) for s in res["substitutes"]]
        return ToolOutcome(res, product_ids=ids, status="ok" if ids else "empty")

    async def _t_get_household_profile(self, conn: asyncpg.Connection, _: Any) -> ToolOutcome:
        ctx = self.ctx
        base: dict[str, Any] = {
            "allergens": ctx.allergens, "diet_tags": sorted(ctx.diet_hard + ctx.diet_soft),
            "avoid_terms": ctx.avoid_terms, "age_verified": ctx.age_verified,
        }
        if ctx.household_id is None:
            note = ("staff-assisted session: constraints entered by staff" if ctx.staff_user_id
                    else "no household profile saved")
            return ToolOutcome({"available": False, **base, "note": note})
        prof = await conn.fetchrow(
            """SELECT adults, children, child_ages, weekly_budget FROM household_profiles
               WHERE retailer_id = $1 AND household_id = $2""",
            ctx.retailer_id, ctx.household_id,
        )
        out: dict[str, Any] = {"available": prof is not None, **base}
        if prof is not None:
            out.update(adults=prof["adults"], children=prof["children"], child_ages=list(prof["child_ages"]),
                       weekly_budget=float(prof["weekly_budget"]) if prof["weekly_budget"] is not None else None)
        pantry = await conn.fetch(
            """SELECT label, qty_estimate, unit::text AS unit FROM pantry_items
               WHERE retailer_id = $1 AND household_id = $2
                 AND (est_runout_on IS NULL OR est_runout_on >= current_date)
               ORDER BY confirmed_at DESC LIMIT 20""",
            ctx.retailer_id, ctx.household_id,
        )
        out["pantry"] = [{"item": clean_text(p["label"], 40), "qty": float(p["qty_estimate"]) if p["qty_estimate"]
                          is not None else None, "unit": p["unit"]} for p in pantry]
        if ctx.personalization:
            cats = await conn.fetch(
                """SELECT c.name_en FROM household_consumption hc
                   JOIN categories c ON c.retailer_id = hc.retailer_id AND c.id = hc.category_id
                   WHERE hc.retailer_id = $1 AND hc.household_id = $2 ORDER BY hc.observations DESC LIMIT 8""",
                ctx.retailer_id, ctx.household_id,
            )
            out["frequent_categories"] = [c["name_en"] for c in cats]
        else:
            out["frequent_categories"] = None
            out["personalization"] = "off (shopper has not consented); do not infer preferences from history"
        return ToolOutcome(out)

    async def _t_set_session_constraints(self, conn: asyncpg.Connection, a: ConstraintsIn) -> ToolOutcome:
        terms = sorted({clean_text(t, 40).lower() for t in a.avoid_terms if clean_text(t, 40)})
        row = await conn.fetchrow(
            """UPDATE ai_sessions SET constraints = jsonb_build_object(
                   'allergens', (SELECT coalesce(jsonb_agg(DISTINCT x), '[]') FROM jsonb_array_elements_text(
                       coalesce(constraints->'allergens', '[]') || to_jsonb($3::text[])) x),
                   'diet_tags', (SELECT coalesce(jsonb_agg(DISTINCT x), '[]') FROM jsonb_array_elements_text(
                       coalesce(constraints->'diet_tags', '[]') || to_jsonb($4::text[])) x),
                   'avoid_terms', (SELECT coalesce(jsonb_agg(DISTINCT x), '[]') FROM jsonb_array_elements_text(
                       coalesce(constraints->'avoid_terms', '[]') || to_jsonb($5::text[])) x),
                   'age_verified', coalesce(constraints->'age_verified', 'false'::jsonb))
               WHERE retailer_id = $1 AND id = $2
               RETURNING *""",
            self.ctx.retailer_id, self.ctx.session_id, list(a.allergens), list(a.diet_tags), terms,
        )
        assert row is not None
        fresh = await load_context(conn, row)
        # Mutate in place so later tool calls in this turn use the stricter filters.
        self.ctx.allergens, self.ctx.diet_hard = fresh.allergens, fresh.diet_hard
        self.ctx.diet_soft, self.ctx.avoid_terms = fresh.diet_soft, fresh.avoid_terms
        return ToolOutcome({"applied": True, "allergens": self.ctx.allergens,
                            "diet_tags": sorted(self.ctx.diet_hard + self.ctx.diet_soft),
                            "avoid_terms": self.ctx.avoid_terms,
                            "note": "Earlier search results did not use these filters: search again."},
                           event={"type": "constraints", "allergens": self.ctx.allergens,
                                  "diet_tags": sorted(self.ctx.diet_hard + self.ctx.diet_soft),
                                  "avoid_terms": self.ctx.avoid_terms})

    async def _t_estimate_quantity(self, conn: asyncpg.Connection, a: EstimateIn) -> ToolOutcome:
        items = []
        for it in a.items:
            pid = parse_uuid(it.product_id)
            if pid is None:
                return _err("product_id must be an id returned by a tool")
            items.append({"product_id": pid, "days": it.days, "adults": it.adults, "children": it.children})
        return ToolOutcome({"estimates": await estimate_items(conn, self.ctx, items)})

    async def _t_ask_followup(self, conn: asyncpg.Connection, a: FollowupIn) -> ToolOutcome:
        asked = await conn.fetchval(
            """UPDATE ai_sessions SET followups_asked = followups_asked + 1
               WHERE retailer_id = $1 AND id = $2 AND followups_asked < $3 RETURNING followups_asked""",
            self.ctx.retailer_id, self.ctx.session_id, MAX_FOLLOWUPS,
        )
        if asked is None:
            return _err("follow-up limit (4) reached: do not ask more questions; proceed with reasonable, "
                        "clearly stated assumptions")
        options = [o for o in (clean_text(x, 40) for x in a.options) if o][:6]
        ev = {"type": "followup", "field": a.field, "question": clean_text(a.question, 160), "options": options,
              "allow_free_text": a.allow_free_text or not options, "remaining": MAX_FOLLOWUPS - int(asked)}
        return ToolOutcome({"asked": True}, event=ev, pause=True)

    async def _t_propose_list(self, conn: asyncpg.Connection, a: ProposeIn) -> ToolOutcome:
        ctx = self.ctx
        grounded = await self.grounded_ids(conn)
        wanted: list[tuple[UUID | None, Any]] = [(parse_uuid(i.product_id), i) for i in a.items]
        sub_ids = {u for _, i in wanted for u in (parse_uuid(s) for s in i.substitute_ids) if u}
        safe = await fetch_products(conn, ctx, [u for u, _ in wanted if u] + list(sub_ids))
        items: list[dict[str, Any]] = []
        dropped: list[dict[str, str]] = []
        seen: set[UUID] = set()
        total = savings = 0.0
        for pid, it in wanted:
            if pid is None or pid not in grounded:
                dropped.append({"product_id": clean_text(it.product_id, 40), "reason": "not_returned_by_tools"})
                continue
            row = safe.get(pid)
            if row is None:
                dropped.append({"product_id": str(pid), "reason": "not_available_for_household"})
                continue
            if pid in seen:
                continue
            seen.add(pid)
            qty = min(50, max(1, math.ceil(it.quantity - 1e-9)))
            c = card(row, ctx.locale)
            unit = c["offer_price"] if c["offer_price"] is not None else c["price"]
            line = round(unit * qty, 2)
            saving = round((c["price"] - unit) * qty, 2)
            subs = []
            for s in it.substitute_ids:
                sid = parse_uuid(s)
                srow = safe.get(sid) if sid and sid in grounded and sid != pid else None
                if srow is not None:
                    sc = card(srow, ctx.locale)
                    sp = sc["offer_price"] if sc["offer_price"] is not None else sc["price"]
                    subs.append({"product_id": sc["product_id"], "display_name": sc["display_name"],
                                 "size": sc["size"], "price": sp, "stock": sc["stock"],
                                 "saving_per_item": round(unit - sp, 2)})
            items.append({**c, "quantity": qty, "line_total": line, "saving": saving,
                          "why": clean_text(it.why, 140), "substitutes": subs[:3]})
            total += line
            savings += saving
        req = a.requirement
        budget = req.budget
        over_budget = budget is not None and total > budget
        unmet = [{"need": clean_text(u.need, 120), "reason": u.reason} for u in a.unmet_needs]
        if over_budget and not any(u["reason"] == "over_budget" for u in unmet):
            unmet.append({"need": clean_text(req.need, 120), "reason": "over_budget"})
        for u in unmet:
            key = normalize_need(u["need"])
            if key:
                await conn.execute(
                    """INSERT INTO unmet_demand (retailer_id, branch_id, normalized_need, reason, sample_queries)
                       VALUES ($1, $2, $3, $4, ARRAY[$5::text])
                       ON CONFLICT (retailer_id, branch_id, normalized_need, reason) DO UPDATE
                         SET request_count = unmet_demand.request_count + 1, last_seen_at = now(),
                             sample_queries = (CASE WHEN cardinality(unmet_demand.sample_queries) >= 5
                                                    OR $5 = ANY(unmet_demand.sample_queries)
                                               THEN unmet_demand.sample_queries
                                               ELSE unmet_demand.sample_queries || $5 END)""",
                    ctx.retailer_id, ctx.branch_id, key, u["reason"], redact_pii(clean_text(u["need"], 120)),
                )
        proposal = {
            "type": "proposal", "summary": clean_text(a.summary, 400), "items": items,
            "total": round(total, 2), "savings": round(savings, 2), "currency": "BDT",
            "budget": budget, "over_budget": over_budget, "unmet_needs": unmet,
            "has_promoted": any(i["promoted"] for i in items),
        }
        requirement = {**req.model_dump(), "need": clean_text(req.need, 200),
                       "use_case": clean_text(req.use_case, 120) or None}
        await conn.execute(
            "UPDATE ai_sessions SET requirement = $3, last_proposal = $4 WHERE retailer_id = $1 AND id = $2",
            ctx.retailer_id, ctx.session_id, jsonable(requirement), jsonable(proposal),
        )
        # Impressions for recommendation analytics; linked to the shopper only with personalization consent.
        shopper = ctx.shopper_id if ctx.personalization else None
        await conn.executemany(
            """INSERT INTO recommendation_events (retailer_id, shopper_id, product_id, event, surface, rank,
                                                  is_promoted, model_version)
               VALUES ($1, $2, $3, 'impression', 'assistant', $4, $5, 'assistant-v1')""",
            [(ctx.retailer_id, shopper, UUID(i["product_id"]), n + 1, i["promoted"]) for n, i in enumerate(items)],
        )
        result = {"shown_to_shopper": True, "items_shown": len(items), "dropped": dropped,
                  "total": round(total, 2), "savings": round(savings, 2), "over_budget": over_budget,
                  "unmet_needs_logged": len(unmet),
                  "next": "Write a 1-3 sentence closing message. Do not repeat individual prices."}
        status = "ok" if items or unmet else "empty"
        return ToolOutcome(result, status=status, event=proposal,
                           product_ids=[UUID(i["product_id"]) for i in items])

    async def _t_add_to_list(self, conn: asyncpg.Connection, a: AddIn) -> ToolOutcome:
        if self.ctx.shopper_id is None:
            return _err("this session has no shopper list (staff assist / kiosk): use propose_list instead")
        grounded = await self.grounded_ids(conn)
        new: list[NewItem] = []
        rejected: list[dict[str, str]] = []
        for it in a.items:
            pid = parse_uuid(it.product_id)
            if pid is None or pid not in grounded:
                rejected.append({"product_id": clean_text(it.product_id, 40), "reason": "not_returned_by_tools"})
            else:
                new.append(NewItem(pid, it.quantity, it.why))
        res = await add_items(conn, self.ctx, new, source="ai", ai_session_id=self.ctx.session_id) if new else {
            "added": [], "rejected": []}
        res["rejected"] = rejected + res["rejected"]
        ev = {"type": "list_updated", **res}
        ids = [UUID(x["product_id"]) for x in res["added"]]
        return ToolOutcome(res, product_ids=ids, status="ok" if ids else "rejected", event=ev)
