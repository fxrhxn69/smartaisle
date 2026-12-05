"""Shopping lists: the active list per branch, AI adds (re-validated against household safety), browse adds
(shopper's explicit choice: allowed with an allergen warning, age gate still enforced), edits with optimistic
concurrency (`version`) for family sharing, and reorder."""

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


LIST_COLS = "id, name, version, budget_cap, branch_id, owner_shopper_id, household_id, status::text AS status"


def display_context(ctx: AiContext) -> AiContext:
    """Items the shopper chose stay visible (with warnings); only the age gate still hides products."""
    from dataclasses import replace

    return replace(ctx, allergens=[], diet_hard=[], avoid_terms=[])


async def active_list_row(conn: asyncpg.Connection, ctx: AiContext) -> asyncpg.Record | None:
    assert ctx.shopper_id is not None
    row: asyncpg.Record | None = await conn.fetchrow(
        f"""SELECT {LIST_COLS} FROM shopping_lists WHERE retailer_id = $1 AND owner_shopper_id = $2
              AND branch_id = $3 AND status = 'active' ORDER BY created_at DESC LIMIT 1""",  # noqa: S608
        ctx.retailer_id, ctx.shopper_id, ctx.branch_id,
    )
    return row


async def list_for_shopper(
    conn: asyncpg.Connection, rid: UUID, shopper_id: UUID, list_id: UUID, *, write: bool = False
) -> asyncpg.Record:
    """Owner, or a member of the household the list is shared with (viewers read-only). Others get 404."""
    from app.core.errors import not_found

    row: asyncpg.Record | None = await conn.fetchrow(
        f"""SELECT {LIST_COLS} FROM shopping_lists l
            WHERE l.retailer_id = $1 AND l.id = $3
              AND (l.owner_shopper_id = $2 OR (l.household_id IS NOT NULL AND EXISTS (
                     SELECT 1 FROM household_members m WHERE m.retailer_id = l.retailer_id
                       AND m.household_id = l.household_id AND m.shopper_id = $2 AND (NOT $4 OR m.role <> 'viewer'))))""",  # noqa: S608
        rid, shopper_id, list_id, write,
    )
    if row is None:
        raise not_found("list")
    return row


async def render_list(conn: asyncpg.Connection, ctx: AiContext, lst: asyncpg.Record) -> dict[str, Any]:
    rows = await conn.fetch(
        """SELECT product_id, qty, source::text AS source, reason, is_promoted, checked FROM shopping_list_items
           WHERE retailer_id = $1 AND list_id = $2 ORDER BY created_at""",
        ctx.retailer_id, lst["id"],
    )
    # Live price/stock/aisle at render time.
    live = await fetch_products(conn, display_context(ctx), [r["product_id"] for r in rows], ai_only=False)
    items = []
    total = savings = 0.0
    for r in rows:
        p = live.get(r["product_id"])
        if p is None:
            items.append({"product_id": str(r["product_id"]), "stock": "unavailable", "quantity": float(r["qty"]),
                          "checked": r["checked"], "source": r["source"]})
            continue
        c = card(p, ctx.locale)
        unit = c["offer_price"] if c["offer_price"] is not None else c["price"]
        total += unit * float(r["qty"])
        savings += (c["price"] - unit) * float(r["qty"])
        warn = allergen_warning(ctx, p)
        items.append({**c, "quantity": float(r["qty"]), "reason": r["reason"], "source": r["source"],
                      "promoted": bool(r["is_promoted"]) or c["promoted"], "checked": r["checked"],
                      "allergen_warning": warn, "line_total": round(unit * float(r["qty"]), 2)})
    return {"list_id": str(lst["id"]), "name": lst["name"], "version": lst["version"], "status": lst["status"],
            "branch_id": str(lst["branch_id"]), "shared": lst["household_id"] is not None, "items": items,
            "estimated_total": round(total, 2), "savings": round(savings, 2), "currency": "BDT"}


async def get_active_list(conn: asyncpg.Connection, ctx: AiContext) -> dict[str, Any] | None:
    lst = await active_list_row(conn, ctx)
    return await render_list(conn, ctx, lst) if lst else None


def check_version(lst: asyncpg.Record, expected: int | None) -> None:
    from app.core.errors import conflict

    if lst["status"] != "active":
        raise conflict("list_not_active", "this list has already been ordered or archived")
    if expected is not None and expected != lst["version"]:
        raise conflict("version_conflict", "the list changed on another device; reload and retry",
                       {"current_version": lst["version"]})


async def bump(conn: asyncpg.Connection, rid: UUID, list_id: UUID) -> None:
    await conn.execute(
        "UPDATE shopping_lists SET version = version + 1, updated_at = now() WHERE retailer_id = $1 AND id = $2",
        rid, list_id,
    )


async def upsert_item(
    conn: asyncpg.Connection, rid: UUID, list_id: UUID, product_id: UUID, qty: float, *, source: str,
    promoted: bool, added_by: UUID | None, accumulate: bool = False,
) -> float:
    q = min(50, max(1, math.ceil(qty - 1e-9)))
    new_qty: float = await conn.fetchval(
        f"""INSERT INTO shopping_list_items (retailer_id, list_id, product_id, qty, source, is_promoted, added_by)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (retailer_id, list_id, product_id) DO UPDATE
              SET qty = {"least(50, shopping_list_items.qty + EXCLUDED.qty)" if accumulate else "EXCLUDED.qty"},
                  checked = false
            RETURNING qty""",  # noqa: S608 - fixed SQL fragments only
        rid, list_id, product_id, q, source, promoted, added_by,
    )
    return float(new_qty)


async def product_for_shopper(conn: asyncpg.Connection, ctx: AiContext, product_id: UUID) -> dict[str, Any]:
    """Explicit shopper choice: safety filters become warnings, but the age gate is a hard 403."""
    from app.core.errors import AppError, not_found

    live = await fetch_products(conn, display_context(ctx), [product_id], ai_only=False)
    row = live.get(product_id)
    if row is not None:
        return row
    min_age = await conn.fetchval(
        "SELECT min_age FROM products WHERE retailer_id = $1 AND id = $2 AND is_active",
        ctx.retailer_id, product_id,
    )
    if min_age and not ctx.age_verified:
        raise AppError(403, "age_restricted", f"this product requires age verification ({min_age}+) in store")
    raise not_found("product")


def allergen_warning(ctx: AiContext, row: dict[str, Any]) -> list[str]:
    return sorted(set(ctx.allergens) & (set(row["allergens"] or []) | set(row["may_contain"] or [])))
