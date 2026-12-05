"""Catalogue queries. Every query filters by retailer_id explicitly (in addition to RLS)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import asyncpg

from app.core.errors import not_found
from app.core.security import Principal
from app.modules.catalogue.schemas import (
    BranchOut,
    CategoryOut,
    OtherBranchStock,
    ProductDetail,
    ProductPage,
    ProductSummary,
    StockStatus,
)

FOOD_DEPARTMENTS = ["grocery", "fresh", "baby", "pet"]


def stock_status(available: Decimal | None, low_at: Decimal | None) -> StockStatus:
    if available is None or available <= 0:
        return "out"
    if low_at is not None and available <= low_at:
        return "low"
    return "in"


def escape_like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True)
class SafetyContext:
    """Safety-critical shopper constraints applied as HARD filters."""

    allergens: list[str]
    age_verified: bool

    @classmethod
    def none(cls) -> SafetyContext:
        return cls(allergens=[], age_verified=False)


async def safety_context(conn: asyncpg.Connection, p: Principal) -> SafetyContext:
    if p.typ != "shopper":
        # Staff browse the full catalogue (staff-assist mode passes a household explicitly in Phase 2).
        return SafetyContext(allergens=[], age_verified=True)
    row = await conn.fetchrow(
        """SELECT s.age_verified_at IS NOT NULL AS age_ok,
                  coalesce((SELECT array_agg(DISTINCT a ORDER BY a)
                            FROM household_members m
                            JOIN household_profiles hp
                              ON hp.retailer_id = m.retailer_id AND hp.household_id = m.household_id
                            CROSS JOIN LATERAL unnest(hp.allergens) a
                            WHERE m.retailer_id = s.retailer_id AND m.shopper_id = s.id), '{}') AS allergens
           FROM shoppers s WHERE s.retailer_id = $1 AND s.id = $2""",
        p.retailer_id, p.sub,
    )
    if row is None:
        return SafetyContext.none()
    return SafetyContext(allergens=list(row["allergens"]), age_verified=bool(row["age_ok"]))


async def ensure_branch(conn: asyncpg.Connection, rid: UUID, branch_id: UUID) -> None:
    ok = await conn.fetchval(
        "SELECT 1 FROM branches WHERE retailer_id = $1 AND id = $2 AND status = 'active'", rid, branch_id
    )
    if not ok:
        raise not_found("branch")


async def list_branches(conn: asyncpg.Connection, rid: UUID) -> list[BranchOut]:
    rows = await conn.fetch(
        """SELECT id, code, name, address, supports::text[] AS supports FROM branches
           WHERE retailer_id = $1 AND status = 'active' ORDER BY name""",
        rid,
    )
    return [BranchOut(**dict(r)) for r in rows]


async def list_categories(conn: asyncpg.Connection, rid: UUID) -> list[CategoryOut]:
    rows = await conn.fetch(
        "SELECT id, parent_id, path, name_en, name_bn, department FROM categories WHERE retailer_id = $1 "
        "ORDER BY path",
        rid,
    )
    return [CategoryOut(**dict(r)) for r in rows]


_PRODUCT_SELECT = """
SELECT p.id, p.sku, p.name_en, p.name_bn, b.name AS brand, b.tier::text AS brand_tier,
       c.path AS category_path, c.department, p.unit_size, p.unit::text AS unit,
       pr.list_price AS price, (i.qty_on_hand - i.qty_reserved) AS available, i.low_stock_at,
       i.aisle, i.shelf, i.next_restock_at, p.diet_tags, p.allergens
       {extra}
FROM products p
JOIN categories c ON c.retailer_id = p.retailer_id AND c.id = p.category_id
LEFT JOIN brands b ON b.retailer_id = p.retailer_id AND b.id = p.brand_id
LEFT JOIN LATERAL (
    SELECT pp.list_price FROM product_prices pp
    WHERE pp.retailer_id = p.retailer_id AND pp.product_id = p.id AND pp.branch_id = $2
      AND pp.valid_from <= now() AND (pp.valid_to IS NULL OR pp.valid_to > now())
    ORDER BY pp.valid_from DESC LIMIT 1) pr ON true
LEFT JOIN inventory i ON i.retailer_id = p.retailer_id AND i.branch_id = $2 AND i.product_id = p.id
"""

# Shared hard filters: active, allergen exclusion (contains + may-contain + unverified food), age gate.
_SAFETY_WHERE = """
  p.retailer_id = $1 AND p.is_active
  AND NOT (p.allergens && $3::text[] OR p.may_contain && $3::text[])
  AND (cardinality($3::text[]) = 0 OR p.allergen_info_verified OR c.department <> ALL($4::text[]))
  AND (p.min_age IS NULL OR $5::bool)
"""

_SEARCH_SCORE = """,
    (CASE WHEN $6::text IS NULL THEN 0
          ELSE ts_rank(p.search_tsv, plainto_tsquery('simple', $6::text))
               + CASE WHEN p.name_en ILIKE $7 OR p.name_bn ILIKE $7 THEN 1 ELSE 0 END END) AS score
"""
_SEARCH_FILTERS = """
  AND ($6::text IS NULL OR p.search_tsv @@ plainto_tsquery('simple', $6::text)
       OR p.name_en ILIKE $7 OR p.name_bn ILIKE $7)
  AND ($8::uuid IS NULL OR c.id = $8 OR c.path LIKE
       (SELECT cc.path FROM categories cc WHERE cc.retailer_id = $1 AND cc.id = $8) || '/%')
  AND ($9::text IS NULL OR c.department = $9)
  AND ($10::numeric IS NULL OR pr.list_price <= $10)
  AND p.diet_tags @> $11::text[]
  AND (NOT $12::bool OR (i.qty_on_hand - i.qty_reserved) > 0)
ORDER BY score DESC, ((i.qty_on_hand - i.qty_reserved) > 0) DESC NULLS LAST, p.name_en, p.id
LIMIT $13 OFFSET $14"""
_DETAIL_EXTRA = ", p.description, p.attributes, p.nutrition, p.may_contain, p.use_cases, p.min_age"
# Product pages SHOW allergen warnings (the shopper navigated there) but age-restricted items stay hidden.
_DETAIL_FILTERS = """
WHERE p.retailer_id = $1 AND p.is_active AND (p.min_age IS NULL OR $3::bool)
  AND (($4::uuid IS NOT NULL AND p.id = $4) OR ($5::text IS NOT NULL AND p.barcode = $5))
LIMIT 1"""
# Composed once at import from constants only; every runtime value is a bind parameter.
_SEARCH_SQL = _PRODUCT_SELECT.format(extra=_SEARCH_SCORE) + "WHERE" + _SAFETY_WHERE + _SEARCH_FILTERS
_DETAIL_SQL = _PRODUCT_SELECT.format(extra=_DETAIL_EXTRA) + _DETAIL_FILTERS


def _summary(r: asyncpg.Record | dict[str, Any], *, staff: bool) -> dict[str, Any]:
    d = dict(r)
    available = d.pop("available")
    low_at = d.pop("low_stock_at")
    d.pop("score", None)
    d["stock_status"] = stock_status(available, low_at)
    d["available_qty"] = available if staff else None
    d["allergens"] = list(d["allergens"] or [])
    d["diet_tags"] = list(d["diet_tags"] or [])
    return d


async def search_products(
    conn: asyncpg.Connection,
    p: Principal,
    *,
    branch_id: UUID,
    q: str | None,
    category_id: UUID | None,
    department: str | None,
    max_price: Decimal | None,
    diet: list[str],
    in_stock_only: bool,
    limit: int,
    offset: int,
) -> ProductPage:
    rid = p.retailer_id
    await ensure_branch(conn, rid, branch_id)
    safety = await safety_context(conn, p)
    q = (q or "").strip() or None
    like = f"%{escape_like(q)}%" if q else None
    rows = await conn.fetch(
        _SEARCH_SQL, rid, branch_id, safety.allergens, FOOD_DEPARTMENTS, safety.age_verified, q, like,
        category_id, department, max_price, diet, in_stock_only, limit + 1, offset,
    )
    items = [ProductSummary(**_summary(r, staff=p.is_staff)) for r in rows[:limit]]
    return ProductPage(items=items, limit=limit, offset=offset, has_more=len(rows) > limit)


async def get_product(
    conn: asyncpg.Connection, p: Principal, *, product_id: UUID | None, barcode: str | None, branch_id: UUID
) -> ProductDetail:
    rid = p.retailer_id
    await ensure_branch(conn, rid, branch_id)
    safety = await safety_context(conn, p)
    r = await conn.fetchrow(_DETAIL_SQL, rid, branch_id, safety.age_verified, product_id, barcode)
    if r is None:
        raise not_found("product")
    d = _summary(r, staff=p.is_staff)
    d["may_contain"] = list(d["may_contain"] or [])
    d["use_cases"] = list(d["use_cases"] or [])
    d["attributes"] = d["attributes"] or {}
    d["allergen_warning"] = sorted(set(safety.allergens) & (set(d["allergens"]) | set(d["may_contain"])))
    others = await conn.fetch(
        """SELECT b.id AS branch_id, b.name AS branch_name, (i.qty_on_hand - i.qty_reserved) AS available,
                  i.low_stock_at
           FROM inventory i JOIN branches b ON b.retailer_id = i.retailer_id AND b.id = i.branch_id
           WHERE i.retailer_id = $1 AND i.product_id = $2 AND i.branch_id <> $3 AND b.status = 'active'
             AND (i.qty_on_hand - i.qty_reserved) > 0
           ORDER BY available DESC LIMIT 3""",
        rid, r["id"], branch_id,
    )
    d["other_branches"] = [
        OtherBranchStock(branch_id=o["branch_id"], branch_name=o["branch_name"],
                         stock_status=stock_status(o["available"], o["low_stock_at"]))
        for o in others
    ]
    return ProductDetail(**d)
