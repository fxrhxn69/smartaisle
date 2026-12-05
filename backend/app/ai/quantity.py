"""Deterministic quantity estimation (the model calls this instead of guessing).

need = (adults * per_adult_day + children * per_child_day) * days          default rate (retailer-seeded)
need = (1 - c) * need + c * household_rate * days                           if personalization consent
need = max(0, need - pantry)                                                confirmed stock at home
packs = ceil(need / pack_size)                                              in comparable base units
Non-consumables or categories without a rate fall back to 1 pack.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import asyncpg

from app.ai.context import AiContext

BASE = {"g": ("g", 1.0), "kg": ("g", 1000.0), "ml": ("ml", 1.0), "l": ("ml", 1000.0),
        "pcs": ("pcs", 1.0), "pack": ("pack", 1.0)}
MAX_PACKS = 50


def to_base(qty: float, unit: str) -> tuple[str, float]:
    base, mult = BASE[unit]
    return base, qty * mult


@dataclass
class Estimate:
    packs: int
    need: float | None      # in base unit
    base_unit: str | None
    basis: str


def estimate_packs(
    *, adults: int, children: int, days: int, pack_size: float, pack_unit: str,
    rate: tuple[float, float, str] | None, household_rate: tuple[float, float] | None = None,
    pantry_base: float = 0.0,
) -> Estimate:
    """rate = (per_adult_day, per_child_day, rate_unit); household_rate = (rate_per_day, confidence)."""
    if rate is None:
        return Estimate(1, None, None, "no consumption rate for this category: 1 pack")
    per_a, per_c, rate_unit = rate
    rate_base, rate_mult = BASE[rate_unit]
    pack_base, pack_qty = to_base(pack_size, pack_unit)
    if rate_base != pack_base or pack_qty <= 0:
        return Estimate(1, None, None, "pack size not comparable with consumption rate: 1 pack")
    need = (adults * per_a + children * per_c) * days * rate_mult
    basis = f"{adults} adult(s), {children} child(ren), {days} day(s) at default rates"
    if household_rate is not None:
        hh_rate, conf = household_rate
        conf = min(max(conf, 0.0), 1.0)
        need = (1 - conf) * need + conf * hh_rate * rate_mult * days
        basis += f", blended with your purchase history ({round(conf * 100)}% weight)"
    if pantry_base > 0:
        need = max(0.0, need - pantry_base)
        basis += ", minus what you have at home"
    if need <= 0:
        return Estimate(0, 0.0, rate_base, basis + ": you likely have enough")
    packs = min(MAX_PACKS, max(1, math.ceil(need / pack_qty - 1e-9)))
    return Estimate(packs, round(need, 1), rate_base, basis)


async def household_size(conn: asyncpg.Connection, ctx: AiContext) -> tuple[int, int, bool]:
    if ctx.household_id is None:
        return 1, 0, False
    row = await conn.fetchrow(
        "SELECT adults, children FROM household_profiles WHERE retailer_id = $1 AND household_id = $2",
        ctx.retailer_id, ctx.household_id,
    )
    if row is None:
        return 1, 0, False
    return int(row["adults"]), int(row["children"]), True


async def estimate_items(
    conn: asyncpg.Connection, ctx: AiContext, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """items: [{product_id: UUID, days, adults|None, children|None}] (already validated)."""
    prof_adults, prof_children, known = await household_size(conn, ctx)
    ids = [i["product_id"] for i in items]
    prods = {r["id"]: r for r in await conn.fetch(
        """SELECT p.id, p.category_id, p.unit_size, p.unit::text AS unit,
                  cr.per_adult_day, cr.per_child_day, cr.unit::text AS rate_unit
           FROM products p
           LEFT JOIN consumption_rates cr ON cr.retailer_id = p.retailer_id AND cr.category_id = p.category_id
           WHERE p.retailer_id = $1 AND p.id = ANY($2::uuid[]) AND p.is_active""",
        ctx.retailer_id, ids,
    )}
    hh: dict[UUID, tuple[float, float]] = {}
    pantry: list[asyncpg.Record] = []
    if ctx.household_id is not None:
        if ctx.personalization:  # purchase-history learning requires personalization consent
            hh = {r["category_id"]: (float(r["rate_per_day"]), float(r["confidence"])) for r in await conn.fetch(
                "SELECT category_id, rate_per_day, confidence FROM household_consumption "
                "WHERE retailer_id = $1 AND household_id = $2", ctx.retailer_id, ctx.household_id)}
        pantry = await conn.fetch(
            """SELECT product_id, category_id, qty_estimate, unit::text AS unit FROM pantry_items
               WHERE retailer_id = $1 AND household_id = $2 AND qty_estimate IS NOT NULL AND unit IS NOT NULL
                 AND (est_runout_on IS NULL OR est_runout_on >= current_date)""",
            ctx.retailer_id, ctx.household_id,
        )
    out: list[dict[str, Any]] = []
    for it in items:
        p = prods.get(it["product_id"])
        if p is None:
            out.append({"product_id": str(it["product_id"]), "error": "unknown product"})
            continue
        adults = it["adults"] if it["adults"] is not None else prof_adults
        children = it["children"] if it["children"] is not None else prof_children
        rate = None
        if p["per_adult_day"] is not None:
            rate = (float(p["per_adult_day"]), float(p["per_child_day"]), p["rate_unit"])
        pantry_base = 0.0
        if rate is not None:
            rate_base = BASE[rate[2]][0]
            for pi in pantry:
                if pi["product_id"] == p["id"] or (pi["product_id"] is None and pi["category_id"] == p["category_id"]):
                    b, q = to_base(float(pi["qty_estimate"]), pi["unit"])
                    if b == rate_base:
                        pantry_base += q
        est = estimate_packs(
            adults=adults, children=children, days=it["days"], pack_size=float(p["unit_size"] or Decimal(0)),
            pack_unit=p["unit"], rate=rate, household_rate=hh.get(p["category_id"]), pantry_base=pantry_base,
        )
        basis = est.basis
        if it["adults"] is None and not known and rate is not None:
            basis += " (household size unknown: assumed 1 adult; ask if it matters)"
        out.append({
            "product_id": str(p["id"]), "quantity": est.packs,
            "need": f"{est.need:g} {est.base_unit}" if est.need is not None else None, "basis": basis,
        })
    return out
