"""Shopping lists (minimal Phase 2 slice: active list + adding validated items). Full list editing,
family sharing and reorder arrive with the shopper app (Phase 3)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import asyncpg

from app.ai.context import AiContext
from app.ai.sanitize import clean_text
from app.ai.search import card, fetch_products


@dataclass
class NewItem:
    product_id: UUID
    quantity: float
    reason: str


async def get_or_create_active_list(
    conn: asyncpg.Connection, rid: UUID, shopper_id: UUID, branch_id: UUID, household_id: UUID | None
) -> UUID:
    lid: UUID | None = await conn.fetchval(
        """SELECT id FROM shopping_lists WHERE retailer_id = $1 AND owner_shopper_id = $2 AND branch_id = $3
             AND status = 'active' ORDER BY created_at DESC LIMIT 1""",
        rid, shopper_id, branch_id,
    )
    if lid is not None:
        return lid
    new_id: UUID = await conn.fetchval(
        """INSERT INTO shopping_lists (retailer_id, owner_shopper_id, household_id, branch_id)
           VALUES ($1, $2, $3, $4) RETURNING id""",
        rid, shopper_id, household_id, branch_id,
    )
    return new_id


async def add_items(
    conn: asyncpg.Connection, ctx: AiContext, items: list[NewItem], *, source: str,
    ai_session_id: UUID | None,
) -> dict[str, Any]:
    """Re-validates every item against the household safety filters before writing."""
    if ctx.shopper_id is None:
        return {"added": [], "rejected": [{"product_id": str(i.product_id), "reason": "no_shopper_list"}
                                          for i in items]}
    lid = await get_or_create_active_list(conn, ctx.retailer_id, ctx.shopper_id, ctx.branch_id, ctx.household_id)
    safe = await fetch_products(conn, ctx, [i.product_id for i in items])
    added: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for it in items:
        row = safe.get(it.product_id)
        if row is None:
            rejected.append({"product_id": str(it.product_id), "reason": "not_available_for_household"})
            continue
        qty = min(50, max(1, math.ceil(it.quantity - 1e-9)))
        await conn.execute(
            """INSERT INTO shopping_list_items (retailer_id, list_id, product_id, qty, source, reason, is_promoted,
                                                ai_session_id, added_by)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
               ON CONFLICT (retailer_id, list_id, product_id) DO UPDATE
                 SET qty = EXCLUDED.qty, reason = EXCLUDED.reason, is_promoted = EXCLUDED.is_promoted,
                     ai_session_id = EXCLUDED.ai_session_id""",
            ctx.retailer_id, lid, it.product_id, qty, source, clean_text(it.reason, 140) or None,
            bool(row["is_promoted"]), ai_session_id, ctx.shopper_id,
        )
        added.append({"product_id": str(it.product_id), "name": row["name_en"], "quantity": qty})
    if added:
        await conn.execute(
            "UPDATE shopping_lists SET version = version + 1, updated_at = now() WHERE retailer_id = $1 AND id = $2",
            ctx.retailer_id, lid,
        )
    return {"list_id": str(lid), "added": added, "rejected": rejected}


async def get_active_list(conn: asyncpg.Connection, ctx: AiContext) -> dict[str, Any] | None:
    assert ctx.shopper_id is not None
    lst = await conn.fetchrow(
        """SELECT id, name, version, budget_cap FROM shopping_lists WHERE retailer_id = $1 AND owner_shopper_id = $2
             AND branch_id = $3 AND status = 'active' ORDER BY created_at DESC LIMIT 1""",
        ctx.retailer_id, ctx.shopper_id, ctx.branch_id,
    )
    if lst is None:
        return None
    rows = await conn.fetch(
        """SELECT product_id, qty, source::text AS source, reason, is_promoted, checked FROM shopping_list_items
           WHERE retailer_id = $1 AND list_id = $2 ORDER BY created_at""",
        ctx.retailer_id, lst["id"],
    )
    # Display data is fetched live (price/stock change); household safety filters still apply.
    live = await fetch_products(conn, ctx, [r["product_id"] for r in rows], ai_only=False)
    items = []
    total = 0.0
    for r in rows:
        p = live.get(r["product_id"])
        c = card(p, ctx.locale) if p else {"product_id": str(r["product_id"]), "stock": "unavailable"}
        unit = (c.get("offer_price") or c.get("price") or 0.0)
        total += float(unit) * float(r["qty"])
        items.append({**c, "quantity": float(r["qty"]), "reason": r["reason"], "source": r["source"],
                      "promoted": bool(r["is_promoted"]), "checked": r["checked"]})
    return {"list_id": str(lst["id"]), "name": lst["name"], "version": lst["version"], "items": items,
            "estimated_total": round(total, 2), "currency": "BDT"}
