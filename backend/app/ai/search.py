"""Hybrid product retrieval for the assistant: vector (pgvector) + full-text + name match, with the
hard safety filters, retailer AI overrides, live price/offer/stock and waste-reduction signals.

Scoring (computed in Python so it is unit-testable and explainable):
    relevance = 0.55 * vector + 0.30 * text_rank + 0.15 * name_match
    final     = relevance * override_weight * business_boost
`business_boost` (near-expiry, overstock, active offer, soft diet match) is applied ONLY to items whose
relevance is within 60% of the best match, so a discounted item can never outrank a clearly better fit.
Cost prices are used inside SQL for the offer margin floor and never selected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import asyncpg

from app.ai.context import AiContext
from app.ai.embeddings import EmbeddingProvider, to_pgvector
from app.ai.sanitize import clean_text, jsonable
from app.modules.catalogue.service import stock_status

_TOKEN = re.compile(r"[\wঀ-৿]+", re.UNICODE)
_STOP = frozenset("""a an and are as at be for from has have i in is it my of on or our the this to we with
need want some any me please buy get find looking""".split())

# Shared projection + safety WHERE. Params: $1 retailer, $2 branch, $3 allergens, $4 food depts,
# $5 age_ok, $6 hard diet tags, $7 diet scopes (departments / category paths), $8 avoid-term ILIKE patterns.
_BASE = """
SELECT p.id, p.name_en, p.name_bn, p.unit_size, p.unit::text AS unit, p.category_id,
       c.path AS category_path, c.name_en AS category_name, c.department, b.name AS brand,
       b.tier::text AS brand_tier, p.diet_tags, p.use_cases, p.nutrition, p.embedding_model,
       p.allergens, p.may_contain, p.min_age,
       pr.list_price, (i.qty_on_hand - i.qty_reserved) AS available, i.low_stock_at, i.aisle, i.shelf,
       i.next_restock_at, ex.near_expiry_on, promo.offer_price,
       coalesce(promo.is_sponsored, false) AS is_promoted, coalesce(ov.weight, 1.0)::float8 AS override_weight
       {extra}
FROM {source}
JOIN categories c ON c.retailer_id = p.retailer_id AND c.id = p.category_id
LEFT JOIN brands b ON b.retailer_id = p.retailer_id AND b.id = p.brand_id
LEFT JOIN LATERAL (
    SELECT pp.list_price, pp.cost_price FROM product_prices pp
    WHERE pp.retailer_id = p.retailer_id AND pp.product_id = p.id AND pp.branch_id = $2
      AND pp.valid_from <= now() AND (pp.valid_to IS NULL OR pp.valid_to > now())
    ORDER BY pp.valid_from DESC LIMIT 1) pr ON true
LEFT JOIN inventory i ON i.retailer_id = p.retailer_id AND i.branch_id = $2 AND i.product_id = p.id
LEFT JOIN LATERAL (
    SELECT min(ib.expires_on) AS near_expiry_on FROM inventory_batches ib
    WHERE ib.retailer_id = p.retailer_id AND ib.branch_id = $2 AND ib.product_id = p.id AND ib.qty > 0
      AND ib.expires_on BETWEEN current_date AND current_date + 3) ex ON true
LEFT JOIN LATERAL (
    SELECT o.offer_price, cm.is_sponsored
    FROM campaign_products cp
    JOIN campaigns cm ON cm.retailer_id = cp.retailer_id AND cm.id = cp.campaign_id
    CROSS JOIN LATERAL (SELECT CASE WHEN cm.discount_kind = 'percent'
                                    THEN round(pr.list_price * (1 - cm.discount_value / 100), 2)
                                    ELSE pr.list_price - cm.discount_value END AS offer_price) o
    WHERE cp.retailer_id = p.retailer_id AND cp.product_id = p.id AND cm.status = 'active'
      AND now() >= cm.starts_at AND now() < cm.ends_at
      AND (cardinality(cm.branch_ids) = 0 OR $2 = ANY(cm.branch_ids))
      AND o.offer_price > 0 AND o.offer_price < pr.list_price
      AND (o.offer_price - pr.cost_price) / o.offer_price * 100 >= cm.min_margin_pct
    ORDER BY o.offer_price, cm.is_sponsored LIMIT 1) promo ON true
LEFT JOIN LATERAL (
    SELECT bool_or(o.action = 'disable') AS disabled,
           exp(sum(CASE o.action WHEN 'boost' THEN ln(1 + o.weight)
                                 WHEN 'demote' THEN -ln(1 + o.weight) ELSE 0 END)) AS weight
    FROM ai_overrides o
    LEFT JOIN categories oc ON oc.retailer_id = o.retailer_id AND oc.id = o.category_id
    WHERE o.retailer_id = p.retailer_id AND o.active
      AND (o.product_id = p.id
           OR (o.category_id IS NOT NULL AND (c.path = oc.path OR c.path LIKE oc.path || '/%')))) ov ON true
WHERE p.retailer_id = $1 AND p.is_active AND p.ai_suggestible AND NOT coalesce(ov.disabled, false)
  AND pr.list_price IS NOT NULL
  AND NOT (p.allergens && $3::text[] OR p.may_contain && $3::text[])
  AND (cardinality($3::text[]) = 0 OR p.allergen_info_verified OR c.department <> ALL($4::text[]))
  AND (p.min_age IS NULL OR $5::bool)
  AND ((c.department <> ALL($7::text[]) AND c.path <> ALL($7::text[])) OR p.diet_tags @> $6::text[])
  AND NOT (p.name_en ILIKE ANY($8::text[]) OR coalesce(p.name_bn, '') ILIKE ANY($8::text[])
           OR coalesce(p.description, '') ILIKE ANY($8::text[]))
"""

# $9 query vector (text), $10 embedding model, $11 tsquery, $12 name patterns, $13 department, $14 tier
_SEARCH_SOURCE = """(
  SELECT DISTINCT u.id FROM (
    (SELECT pv.id FROM products pv
      WHERE $9::text IS NOT NULL AND pv.retailer_id = $1 AND pv.embedding_model = $10
        AND pv.embedding IS NOT NULL
      ORDER BY pv.embedding <=> $9::text::vector LIMIT 80)
    UNION ALL
    (SELECT pk.id FROM products pk
      WHERE pk.retailer_id = $1 AND $11::text IS NOT NULL AND pk.search_tsv @@ to_tsquery('simple', $11::text)
      LIMIT 300)
    UNION ALL
    (SELECT pn.id FROM products pn
      WHERE pn.retailer_id = $1
        AND (pn.name_en ILIKE ANY($12::text[]) OR coalesce(pn.name_bn, '') ILIKE ANY($12::text[]))
      LIMIT 100)
  ) u) cand
JOIN products p ON p.retailer_id = $1 AND p.id = cand.id"""
_SEARCH_EXTRA = """,
       CASE WHEN $9::text IS NOT NULL AND p.embedding_model = $10
            THEN 1 - (p.embedding <=> $9::text::vector) END AS vec_sim,
       CASE WHEN $11::text IS NOT NULL
            THEN ts_rank(p.search_tsv, to_tsquery('simple', $11::text), 32) ELSE 0 END AS text_rank,
       (p.name_en ILIKE ANY($12::text[]) OR coalesce(p.name_bn, '') ILIKE ANY($12::text[])) AS name_hit"""
_SEARCH_SQL = (
    _BASE.format(extra=_SEARCH_EXTRA, source=_SEARCH_SOURCE)
    + " AND ($13::text IS NULL OR c.department = $13::text) AND ($14::text IS NULL OR b.tier::text = $14::text)"
)
# $9 product ids
_BY_IDS_SQL = _BASE.format(extra="", source="products p") + " AND p.id = ANY($9::uuid[])"
_AI_ONLY = "AND p.ai_suggestible AND NOT coalesce(ov.disabled, false)"
# Display of items already on a list: same safety filters, but retailer AI kill-switches don't hide them.
_DISPLAY_BY_IDS_SQL = _BY_IDS_SQL.replace(_AI_ONLY, "")
assert _AI_ONLY in _BY_IDS_SQL
# $9 category id, $10 exclude product id
_BY_CATEGORY_SQL = (
    _BASE.format(extra="", source="products p")
    + " AND p.category_id = $9::uuid AND p.id <> $10::uuid ORDER BY p.name_en LIMIT 200"
)


def tokens(text: str) -> list[str]:
    out: list[str] = []
    for t in _TOKEN.findall(text.replace("_", " ").lower()):
        if t in _STOP or len(t) < 2 or t in out:
            continue
        out.append(t)
    return out[:12]


def build_tsquery(toks: list[str]) -> str | None:
    """OR-query of sanitized tokens (each matches [\\w bengali]+ so tsquery syntax cannot be injected)."""
    parts = [f"{t}:*" if len(t) >= 4 else t for t in toks if not t.isdigit()]
    return " | ".join(parts) or None


def name_patterns(query: str, toks: list[str]) -> list[str]:
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    pats = [f"%{esc(query.strip())}%"] if query.strip() else []
    pats += [f"%{esc(t)}%" for t in toks if len(t) >= 3]
    return pats


def overstock(available: Decimal | None, low_at: Decimal | None) -> bool:
    if available is None:
        return False
    return available >= max(Decimal(40), Decimal(6) * (low_at or Decimal(0)))


def size_label(unit_size: Decimal | None, unit: str) -> str:
    if unit_size is None:
        return unit
    n = unit_size.normalize()
    return f"{n:f} {unit}"


def card(r: dict[str, Any], locale: str, match: str | None = None) -> dict[str, Any]:
    """Minimal, sanitized product view returned to the model / shopper. No cost, no raw stock counts."""
    status = stock_status(r["available"], r["low_stock_at"])
    aisle = f"{r['aisle']} / {r['shelf']}" if r.get("aisle") and r.get("shelf") else r.get("aisle")
    out: dict[str, Any] = {
        "product_id": str(r["id"]),
        "name": clean_text(r["name_en"], 100),
        "name_bn": clean_text(r["name_bn"], 100) or None,
        "brand": clean_text(r["brand"], 40) or None,
        "brand_tier": r["brand_tier"],
        "size": size_label(r["unit_size"], r["unit"]),
        "category": r["category_name"],
        "price": float(r["list_price"]),
        "offer_price": float(r["offer_price"]) if r["offer_price"] is not None else None,
        "currency": "BDT",
        "stock": status,
        "aisle": aisle if status != "out" else None,
        "restock_on": r["next_restock_at"].isoformat() if status == "out" and r["next_restock_at"] else None,
        "near_expiry": r["near_expiry_on"] is not None,
        "overstock": overstock(r["available"], r["low_stock_at"]),
        "promoted": bool(r["is_promoted"]),
        "diet_tags": list(r["diet_tags"] or []),
    }
    if match:
        out["match"] = clean_text(match, 80)
    if locale == "bn" and out["name_bn"]:
        out["display_name"] = out["name_bn"]
    else:
        out["display_name"] = out["name"]
    return out


@dataclass
class Scored:
    row: dict[str, Any]
    relevance: float
    score: float
    match: str


def match_reason(row: dict[str, Any], toks: list[str]) -> str:
    for uc in row.get("use_cases") or []:
        words = tokens(uc)
        if any(w.startswith(t) or t.startswith(w) for t in toks if len(t) >= 3 for w in words):
            return f"good for: {uc}"
    if row.get("name_hit"):
        return "name match"
    if (row.get("text_rank") or 0) > 0:
        return "matches description"
    return "similar product"


def score_rows(
    rows: list[dict[str, Any]], toks: list[str], *, has_vector: bool, min_sim: float, soft_diet: list[str]
) -> list[Scored]:
    scored: list[Scored] = []
    for r in rows:
        vec = r.get("vec_sim")
        ts = min(1.0, float(r.get("text_rank") or 0) * 3)
        name = 1.0 if r.get("name_hit") else 0.0
        vec_ok = vec is not None and float(vec) >= min_sim
        if not (name or ts > 0 or vec_ok):
            continue  # vector-only and below the relevance floor: not a real match
        if has_vector:
            v = max(0.0, (float(vec) - min_sim) / (1 - min_sim)) if vec is not None else 0.0
            rel = 0.55 * v + 0.30 * ts + 0.15 * name
        else:
            rel = (0.30 * ts + 0.15 * name) / 0.45
        scored.append(Scored(r, rel, rel * float(r["override_weight"]), match_reason(r, toks)))
    if not scored:
        return []
    best = max(s.relevance for s in scored)
    for s in scored:
        r = s.row
        boost = 1.0
        if s.relevance >= 0.6 * best:
            if r["near_expiry_on"] is not None:
                boost *= 1.08
            if overstock(r["available"], r["low_stock_at"]):
                boost *= 1.05
            if r["offer_price"] is not None:
                boost *= 1.05
            if soft_diet and set(soft_diet) & set(r["diet_tags"] or []):
                boost *= 1.10
        if (r["available"] or 0) <= 0:
            boost *= 0.5
        s.score *= boost
    scored.sort(key=lambda s: (-s.score, str(s.row["id"])))
    return scored


async def hybrid_search(
    conn: asyncpg.Connection,
    ctx: AiContext,
    embedder: EmbeddingProvider,
    *,
    query: str,
    department: str | None = None,
    max_unit_price: float | None = None,
    brand_tier: str | None = None,
    include_out_of_stock: bool = False,
    limit: int = 8,
) -> list[dict[str, Any]]:
    query = clean_text(query, 200)
    toks = tokens(query)
    tsq = build_tsquery(toks)
    has_vector = bool(await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM products WHERE retailer_id = $1 AND embedding_model = $2)",
        ctx.retailer_id, embedder.name,
    ))
    qvec = to_pgvector(embedder.embed_query(query)) if has_vector and query else None
    rows = await conn.fetch(
        _SEARCH_SQL, ctx.retailer_id, ctx.branch_id, *ctx.safety_params(),
        qvec, embedder.name, tsq, name_patterns(query, toks), department, brand_tier,
    )
    scored = score_rows([dict(r) for r in rows], toks, has_vector=has_vector,
                        min_sim=embedder.min_similarity, soft_diet=ctx.diet_soft)
    out: list[dict[str, Any]] = []
    for s in scored:
        r = s.row
        effective = r["offer_price"] if r["offer_price"] is not None else r["list_price"]
        if max_unit_price is not None and float(effective) > max_unit_price:
            continue
        if not include_out_of_stock and (r["available"] or 0) <= 0:
            continue
        c = card(r, ctx.locale, s.match)
        c["_relevance"] = round(s.relevance, 4)
        out.append(c)
        if len(out) >= limit:
            break
    return out


async def fetch_products(
    conn: asyncpg.Connection, ctx: AiContext, ids: list[UUID], *, ai_only: bool = True
) -> dict[UUID, dict[str, Any]]:
    """Hydrate products that pass ALL safety filters for this context (unsafe ids are simply absent)."""
    if not ids:
        return {}
    sql = _BY_IDS_SQL if ai_only else _DISPLAY_BY_IDS_SQL
    rows = await conn.fetch(sql, ctx.retailer_id, ctx.branch_id, *ctx.safety_params(), ids)
    return {r["id"]: dict(r) for r in rows}


async def category_candidates(
    conn: asyncpg.Connection, ctx: AiContext, category_id: UUID, exclude: UUID
) -> list[dict[str, Any]]:
    rows = await conn.fetch(_BY_CATEGORY_SQL, ctx.retailer_id, ctx.branch_id, *ctx.safety_params(),
                            category_id, exclude)
    return [dict(r) for r in rows]


async def other_branches(conn: asyncpg.Connection, ctx: AiContext, product_id: UUID) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """SELECT b.name AS branch, (i.qty_on_hand - i.qty_reserved) AS available, i.low_stock_at
           FROM inventory i JOIN branches b ON b.retailer_id = i.retailer_id AND b.id = i.branch_id
           WHERE i.retailer_id = $1 AND i.product_id = $2 AND i.branch_id <> $3 AND b.status = 'active'
             AND (i.qty_on_hand - i.qty_reserved) > 0
           ORDER BY available DESC, b.name LIMIT 3""",
        ctx.retailer_id, product_id, ctx.branch_id,
    )
    return [jsonable({"branch": r["branch"], "stock": stock_status(r["available"], r["low_stock_at"])})
            for r in rows]
