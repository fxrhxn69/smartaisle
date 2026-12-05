"""Deterministic demo seed: 2 retailers, branches, staff, 300+ products each, prices, inventory, batches.

    python -m seed.seed --dsn postgresql://postgres:...@localhost:5432/smartaisle

Uses a privileged DSN (owner / BYPASSRLS) but still sets the tenant GUC per retailer, so it also
works where the owner is subject to FORCE ROW LEVEL SECURITY. Refuses to run when SA_ENV=prod.
Idempotent: retailers whose slug already exists are skipped.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import asyncpg

from app.ai.embeddings import EmbeddingProvider, embed_products, get_embedder
from app.core.db import _init_connection
from app.core.security import hash_password
from seed.catalog import (
    ALLERGENS,
    BRANDS,
    CATEGORIES,
    CONSUMPTION_RATES,
    DEPARTMENTS,
    ITEMS,
    PRIVATE_LABEL_GROUPS,
    UNVERIFIED_ALLERGEN_BRANDS,
)

TIER_MULT = {"value": 0.88, "mainstream": 1.0, "premium": 1.3}
AISLE_PREFIX = {"grocery": "G", "fresh": "F", "household": "H", "hardware": "T", "personal_care": "P",
                "baby": "B", "electronics": "E", "toys_gifts": "Y", "stationery": "S", "pet": "K"}
DEFAULT_STAFF_PASSWORD = "SmartAisle-dev-2026!"  # noqa: S105 - dev/test only; overridden by SA_SEED_STAFF_PASSWORD


@dataclass
class RetailerSpec:
    slug: str
    name: str
    short: str
    branches: list[tuple[str, str, str]]  # code, name, address
    rng_seed: int


RETAILERS = [
    RetailerSpec("demo-mart", "Demo Mart", "DemoMart", [
        ("GUL", "Demo Mart Gulshan", "Gulshan 2, Dhaka"),
        ("DHN", "Demo Mart Dhanmondi", "Road 27, Dhanmondi, Dhaka"),
        ("UTT", "Demo Mart Uttara", "Sector 7, Uttara, Dhaka"),
    ], 42),
    RetailerSpec("city-grocer", "City Grocer", "CityGrocer", [
        ("CTG", "City Grocer Agrabad", "Agrabad, Chattogram"),
        ("SYL", "City Grocer Zindabazar", "Zindabazar, Sylhet"),
    ], 7),
]


@dataclass
class SeedSummary:
    retailers: dict[str, dict[str, Any]] = field(default_factory=dict)


def money(x: float) -> Decimal:
    """Round to nearest 5 taka below 1000, nearest 10 above (shelf-price style)."""
    step = 5 if x < 1000 else 10
    return Decimal(max(step, round(x / step) * step)).quantize(Decimal("0.01"), ROUND_HALF_UP)


def fmt_size(size: float, unit: str) -> str:
    s = f"{size:g}"
    return f"{s}{unit}" if unit in ("g", "kg", "ml", "l") else (f"{s} pcs" if unit == "pcs" else f"{s} pack")


def ean13(rng: random.Random) -> str:
    digits = [rng.randint(0, 9) for _ in range(12)]
    check = (10 - sum(d * (3 if i % 2 else 1) for i, d in enumerate(digits)) % 10) % 10
    return "".join(map(str, digits)) + str(check)


def expand_products(spec: RetailerSpec, rng: random.Random) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in ITEMS:
        brands = list(BRANDS[item["brands"]])
        if item["brands"] in PRIVATE_LABEL_GROUPS:
            brands = [(f"{spec.short} Choice", "value"), *brands]
        variants: list[tuple[str, float, dict[str, Any], float | None]]
        if item["variants"]:
            variants = [(label, 1, attrs, price) for label, attrs, price in item["variants"]]
        else:
            variants = [(fmt_size(s, item["unit"]), s, {}, None) for s in item["sizes"]]
        for brand, tier in brands:
            for label, size, attrs, fixed in variants:
                base = fixed if fixed is not None else item["ppu"] * (size ** 0.95)
                out.append({
                    "id": uuid.UUID(int=rng.getrandbits(128), version=4),
                    "sku": f"{spec.short[:3].upper()}-{len(out) + 1:05d}",
                    "barcode": ean13(rng),
                    "name_en": f"{brand} {item['name']} {label}",
                    "name_bn": f"{item['bn']} {label}" if item["bn"] else None,
                    "description": item["desc"],
                    "cat": item["cat"],
                    "brand": brand,
                    "tier": tier,
                    "unit_size": Decimal(str(size)),
                    "unit": item["unit"],
                    "attributes": {**item["attrs"], **attrs},
                    "nutrition": item["nutr"],
                    "allergens": item["allergens"],
                    "may_contain": item["may"],
                    "verified": brand not in UNVERIFIED_ALLERGEN_BRANDS,
                    "diet_tags": item["diet"],
                    "use_cases": item["uses"],
                    "shelf_life_days": item["shelf"],
                    "min_age": item["min_age"],
                    "base_price": base * TIER_MULT[tier],
                })
    return out


async def seed_retailer(conn: asyncpg.Connection, spec: RetailerSpec, staff_password: str) -> dict[str, Any]:
    rng = random.Random(spec.rng_seed)
    rid = uuid.UUID(int=rng.getrandbits(128), version=4)
    today = date.today()
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.retailer_id', $1, true)", str(rid))
        await conn.execute(
            """INSERT INTO retailers (id, slug, name, branding, settings) VALUES ($1, $2, $3, $4, $5)""",
            rid, spec.slug, spec.name, {"app_name": spec.name, "primary_color": "#0B7A4B"},
            {"kiosk_idle_seconds": 90, "ai": {"enabled": True}},
        )
        branch_ids: list[uuid.UUID] = []
        for code, name, addr in spec.branches:
            bid = uuid.UUID(int=rng.getrandbits(128), version=4)
            branch_ids.append(bid)
            await conn.execute(
                """INSERT INTO branches (id, retailer_id, code, name, address, supports)
                   VALUES ($1, $2, $3, $4, $5, '{pickup,delivery,in_store}')""",
                bid, rid, code, name, addr,
            )
        staff_hash = hash_password(staff_password)
        for role, scope in (("retailer_admin", []), ("manager", []), ("staff", [branch_ids[0]])):
            local = {"retailer_admin": "admin"}.get(role, role)
            await conn.execute(
                """INSERT INTO staff_users (retailer_id, email, full_name, password_hash, role, branch_ids)
                   VALUES ($1, $2, $3, $4, $5, $6)""",
                rid, f"{local}@{spec.slug}.example", f"{spec.name} {role.replace('_', ' ').title()}",
                staff_hash, role, scope,
            )

        # Categories: department roots + leaves
        cat_ids: dict[str, uuid.UUID] = {}
        for dept, (en, bn) in DEPARTMENTS.items():
            cat_ids[dept] = uuid.UUID(int=rng.getrandbits(128), version=4)
            await conn.execute(
                """INSERT INTO categories (id, retailer_id, parent_id, slug, path, name_en, name_bn, department)
                   VALUES ($1, $2, NULL, $3, $3, $4, $5, $3)""",
                cat_ids[dept], rid, dept, en, bn,
            )
        for path, (cat_en, cat_bn) in CATEGORIES.items():
            dept, slug = path.split("/")
            cat_ids[path] = uuid.UUID(int=rng.getrandbits(128), version=4)
            await conn.execute(
                """INSERT INTO categories (id, retailer_id, parent_id, slug, path, name_en, name_bn, department)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8)""",
                cat_ids[path], rid, cat_ids[dept], slug, path, cat_en, cat_bn, dept,
            )

        products = expand_products(spec, rng)
        brand_ids: dict[str, uuid.UUID] = {}
        for p in products:
            if p["brand"] not in brand_ids:
                brand_ids[p["brand"]] = uuid.UUID(int=rng.getrandbits(128), version=4)
                await conn.execute(
                    "INSERT INTO brands (id, retailer_id, name, tier, is_private_label) VALUES ($1, $2, $3, $4, $5)",
                    brand_ids[p["brand"]], rid, p["brand"], p["tier"], p["brand"].endswith(" Choice"),
                )
        await conn.executemany(
            """INSERT INTO products (id, retailer_id, sku, barcode, name_en, name_bn, description, category_id,
                 brand_id, unit_size, unit, attributes, nutrition, allergens, may_contain, allergen_info_verified,
                 diet_tags, use_cases, shelf_life_days, min_age)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20)""",
            [(p["id"], rid, p["sku"], p["barcode"], p["name_en"], p["name_bn"], p["description"],
              cat_ids[p["cat"]], brand_ids[p["brand"]], p["unit_size"], p["unit"], p["attributes"],
              p["nutrition"], p["allergens"], p["may_contain"], p["verified"], p["diet_tags"], p["use_cases"],
              p["shelf_life_days"], p["min_age"]) for p in products],
        )

        price_rows, inv_rows, batch_rows = [], [], []
        for b_idx, bid in enumerate(branch_ids):
            for p in products:
                list_price = money(p["base_price"] * (1 + 0.02 * b_idx))
                cost = (list_price * Decimal(str(rng.uniform(0.70, 0.86)))).quantize(Decimal("0.01"))
                price_rows.append((rid, p["id"], bid, list_price, cost))
                roll = rng.random()
                low_at = Decimal(5)
                if roll < 0.07:
                    qty = Decimal(0)
                elif roll < 0.18:
                    qty = Decimal(rng.randint(1, 5))
                else:
                    qty = Decimal(rng.randint(8, 150))
                dept = p["cat"].split("/")[0]
                cat_index = list(CATEGORIES).index(p["cat"])
                inv_rows.append((
                    rid, bid, p["id"], qty, low_at, f"{AISLE_PREFIX[dept]}{cat_index % 6 + 1}",
                    f"S{rng.randint(1, 5)}", today + timedelta(days=rng.randint(1, 6)) if qty == 0 else None,
                ))
                if qty > 0 and p["shelf_life_days"]:
                    life = p["shelf_life_days"]
                    days = rng.randint(1, life) if life <= 60 else rng.randint(20, life)
                    batch_rows.append((rid, bid, p["id"], f"B{rng.randint(1000, 9999)}", qty,
                                       today + timedelta(days=days)))
        await conn.executemany(
            """INSERT INTO product_prices (retailer_id, product_id, branch_id, list_price, cost_price,
                                           valid_from) VALUES ($1, $2, $3, $4, $5, now() - interval '30 days')""",
            price_rows,
        )
        await conn.executemany(
            """INSERT INTO inventory (retailer_id, branch_id, product_id, qty_on_hand, low_stock_at, aisle, shelf,
                                      next_restock_at, synced_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8, now())""",
            inv_rows,
        )
        await conn.executemany(
            """INSERT INTO inventory_batches (retailer_id, branch_id, product_id, batch_code, qty, expires_on)
               VALUES ($1, $2, $3, $4, $5, $6)""",
            batch_rows,
        )
    depts = sorted({p["cat"].split("/")[0] for p in products})
    return {"id": str(rid), "products": len(products), "branches": len(branch_ids), "departments": depts}


async def seed_ai_defaults(conn: asyncpg.Connection, rid: uuid.UUID, embedder: EmbeddingProvider) -> int:
    """Idempotent: default consumption rates + embeddings for products missing one (also run for
    retailers seeded before Phase 2)."""
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.retailer_id', $1, true)", str(rid))
        cats = {r["path"]: r["id"] for r in await conn.fetch(
            "SELECT path, id FROM categories WHERE retailer_id = $1", rid)}
        await conn.executemany(
            """INSERT INTO consumption_rates (retailer_id, category_id, unit, per_adult_day, per_child_day, notes)
               VALUES ($1, $2, $3, $4, $5, 'seed default') ON CONFLICT (retailer_id, category_id) DO NOTHING""",
            [(rid, cats[path], unit, a, c) for path, (unit, a, c) in CONSUMPTION_RATES.items() if path in cats],
        )
        return await embed_products(conn, rid, embedder)


async def seed(dsn: str, staff_password: str | None = None) -> SeedSummary:
    if os.environ.get("SA_ENV") == "prod":
        raise SystemExit("refusing to seed demo data in prod")
    pw = staff_password or os.environ.get("SA_SEED_STAFF_PASSWORD") or DEFAULT_STAFF_PASSWORD
    conn = await asyncpg.connect(dsn)
    await _init_connection(conn)
    summary = SeedSummary()
    embedder = get_embedder(os.environ.get("SA_EMBEDDING_PROVIDER", "hashing"),
                            os.environ.get("SA_EMBEDDING_MODEL_NAME", ""))
    try:
        await conn.executemany(
            "INSERT INTO allergens (code, name_en, name_bn) VALUES ($1, $2, $3) ON CONFLICT (code) DO NOTHING",
            ALLERGENS,
        )
        for spec in RETAILERS:
            exists = await conn.fetchval("SELECT id FROM resolve_retailer($1)", spec.slug)
            if exists:
                summary.retailers[spec.slug] = {"id": str(exists), "skipped": True}
            else:
                summary.retailers[spec.slug] = await seed_retailer(conn, spec, pw)
            rid = uuid.UUID(summary.retailers[spec.slug]["id"])
            summary.retailers[spec.slug]["embedded"] = await seed_ai_defaults(conn, rid, embedder)
    finally:
        await conn.close()
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=os.environ.get("SA_MIGRATE_DATABASE_URL"))
    args = ap.parse_args()
    if not args.dsn:
        raise SystemExit("--dsn or SA_MIGRATE_DATABASE_URL required")
    result = asyncio.run(seed(args.dsn))
    for slug, info in result.retailers.items():
        print(slug, info)
    print("staff logins: admin@<slug>.example / manager@<slug>.example / staff@<slug>.example "
          "(password from SA_SEED_STAFF_PASSWORD or the dev default in seed/seed.py)")


if __name__ == "__main__":
    main()
