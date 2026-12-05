"""Substitution engine. Retailer rules always override the AI ranking:

- never_substitute (product or category)  -> no substitutes at all
- block_pair (source -> target)           -> target excluded
- prefer_target (source/category -> tgt)  -> target pinned first (if safe and in stock)
- category_policy params                  -> {"max_price_increase_pct": 10, "same_brand_tier": true}

Every candidate also passes the household safety filters (allergens, diet, age, AI overrides) because
candidates are loaded through search.fetch_products / category_candidates.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

import asyncpg

from app.ai.context import AiContext
from app.ai.quantity import BASE
from app.ai.search import card, category_candidates, fetch_products

TIER_RANK = {"value": 0, "mainstream": 1, "premium": 2}


def unit_price(price: Decimal | float | None, size: Decimal | float | None, unit: str) -> tuple[float, str] | None:
    if price is None or size is None or float(size) <= 0:
        return None
    base, mult = BASE[unit]
    qty = float(size) * mult
    per = {"g": 1000.0, "ml": 1000.0}.get(base, 1.0)  # quote per kg / per litre / per piece
    label = {"g": "kg", "ml": "l"}.get(base, base)
    return float(price) / qty * per, label


def effective(r: dict[str, Any]) -> Decimal:
    v: Decimal = r["offer_price"] if r.get("offer_price") is not None else r["list_price"]
    return v


def compare_text(src: dict[str, Any], cand: dict[str, Any]) -> str:
    notes: list[str] = []
    st, ct = src.get("brand_tier"), cand.get("brand_tier")
    if st and ct and st != ct:
        notes.append(f"{ct} brand (original: {st})")
    elif st and ct:
        notes.append("same brand tier")
    sn, cn = src.get("nutrition") or {}, cand.get("nutrition") or {}
    for key, label in (("sugar_g", "sugar"), ("sodium_mg", "sodium"), ("protein_g", "protein")):
        if key in sn and key in cn and sn[key] != cn[key]:
            unit = "mg" if key.endswith("mg") else "g"
            direction = "more" if cn[key] > sn[key] else "less"
            notes.append(f"{direction} {label} ({cn[key]:g} vs {sn[key]:g} {unit}/100)")
            break
    return "; ".join(notes)[:120]


async def _source(conn: asyncpg.Connection, ctx: AiContext, pid: UUID) -> dict[str, Any] | None:
    row = await conn.fetchrow(
        """SELECT p.id, p.category_id, p.unit_size, p.unit::text AS unit, b.tier::text AS brand_tier,
                  p.nutrition, pr.list_price
           FROM products p
           LEFT JOIN brands b ON b.retailer_id = p.retailer_id AND b.id = p.brand_id
           LEFT JOIN LATERAL (
             SELECT pp.list_price FROM product_prices pp
             WHERE pp.retailer_id = p.retailer_id AND pp.product_id = p.id AND pp.branch_id = $3
               AND pp.valid_from <= now() AND (pp.valid_to IS NULL OR pp.valid_to > now())
             ORDER BY pp.valid_from DESC LIMIT 1) pr ON true
           WHERE p.retailer_id = $1 AND p.id = $2""",
        ctx.retailer_id, pid, ctx.branch_id,
    )
    return dict(row) if row else None


async def get_substitutes(
    conn: asyncpg.Connection, ctx: AiContext, product_id: UUID, purpose: str, limit: int
) -> dict[str, Any]:
    src = await _source(conn, ctx, product_id)
    if src is None:
        return {"substitutes": [], "note": "unknown product"}
    rules = await conn.fetch(
        """SELECT rule_type::text AS rule_type, target_product_id, params FROM substitution_rules
           WHERE retailer_id = $1 AND active
             AND (source_product_id = $2 OR source_category_id = $3)
           ORDER BY priority, created_at""",
        ctx.retailer_id, product_id, src["category_id"],
    )
    if any(r["rule_type"] == "never_substitute" for r in rules):
        return {"substitutes": [], "note": "retailer policy: this item is never substituted"}
    blocked = {r["target_product_id"] for r in rules if r["rule_type"] == "block_pair"}
    preferred = [r["target_product_id"] for r in rules
                 if r["rule_type"] == "prefer_target" and r["target_product_id"] not in blocked]
    policy: dict[str, Any] = {}
    for r in rules:
        if r["rule_type"] == "category_policy":
            for k, v in (r["params"] or {}).items():
                policy.setdefault(k, v)

    cands = {c["id"]: c for c in await category_candidates(conn, ctx, src["category_id"], product_id)}
    pinned = await fetch_products(conn, ctx, [p for p in preferred if p is not None and p != product_id])
    cands.update(pinned)

    src_up = unit_price(src["list_price"], src["unit_size"], src["unit"])
    max_inc = policy.get("max_price_increase_pct")
    results: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for cid, c in cands.items():
        if cid in blocked or (c["available"] or 0) <= 0:
            continue
        price = effective(c)
        c_up = unit_price(price, c["unit_size"], c["unit"])
        comparable = src_up is not None and c_up is not None and src_up[1] == c_up[1]
        if src["list_price"] is not None and max_inc is not None:
            if float(price) > float(src["list_price"]) * (1 + float(max_inc) / 100):
                continue
        if policy.get("same_brand_tier") and c["brand_tier"] != src["brand_tier"]:
            continue
        if purpose == "cheaper":
            if comparable:
                assert src_up is not None and c_up is not None
                if c_up[0] >= src_up[0]:
                    continue
            elif src["list_price"] is None or price >= src["list_price"]:
                continue
        if purpose == "dietary" and ctx.diet_soft and not (set(ctx.diet_soft) & set(c["diet_tags"] or [])):
            continue
        tier_gap = abs(TIER_RANK.get(c["brand_tier"] or "", 1) - TIER_RANK.get(src["brand_tier"] or "", 1))
        size_gap = 0.0
        if src["unit_size"] and c["unit_size"] and BASE[src["unit"]][0] == BASE[c["unit"]][0]:
            a = float(src["unit_size"]) * BASE[src["unit"]][1]
            b = float(c["unit_size"]) * BASE[c["unit"]][1]
            size_gap = abs(a - b) / max(a, b)
        upv = c_up[0] if comparable and c_up else float(price)
        key: tuple[Any, ...]
        if purpose == "cheaper":
            key = (cid not in pinned, upv, tier_gap, str(cid))
        else:
            key = (cid not in pinned, tier_gap + size_gap, c["near_expiry_on"] is None, upv, str(cid))
        item = card(c, ctx.locale)
        if c_up:
            item["unit_price"] = f"{c_up[0]:.2f} BDT per {c_up[1]}"
        if src["list_price"] is not None:
            item["saving_vs_original"] = round(float(src["list_price"]) - float(price), 2)
        if comparable and src_up and c_up:
            item["unit_price_change_pct"] = round((c_up[0] - src_up[0]) / src_up[0] * 100, 1)
        item["comparison"] = compare_text(src, c)
        item["retailer_preferred"] = cid in pinned
        results.append((key, item))
    results.sort(key=lambda t: t[0])
    subs = [it for _, it in results[:limit]]
    out: dict[str, Any] = {"substitutes": subs}
    if not subs:
        out["note"] = "no acceptable substitute in stock"
    if src_up:
        out["original_unit_price"] = f"{src_up[0]:.2f} BDT per {src_up[1]}"
    return out
