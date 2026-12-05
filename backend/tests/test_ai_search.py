"""Hybrid search, safety filters, retailer overrides, offers and substitution rules against the seeded DB.
Queries run through the NON-privileged app pool inside tenant_tx, so RLS is enforced."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from app.ai.context import AiContext
from app.ai.quantity import estimate_items
from app.ai.search import fetch_products, hybrid_search
from app.ai.substitutes import get_substitutes
from app.core.db import tenant_tx

from .conftest import RetailerWorld


def ctx_for(w: RetailerWorld, **kw: Any) -> AiContext:
    return AiContext(retailer_id=w.id, branch_id=w.branches[0], **{"locale": "en", **kw})


@asynccontextmanager
async def conn_for(services: Any, w: RetailerWorld) -> AsyncIterator[asyncpg.Connection]:
    async with tenant_tx(services.pool, w.id) as conn:
        yield conn


async def search(services: Any, ctx: AiContext, q: str, **kw: Any) -> list[dict[str, Any]]:
    async with tenant_tx(services.pool, ctx.retailer_id) as conn:
        return await hybrid_search(conn, ctx, services.embedder, query=q, include_out_of_stock=True, **kw)


async def facts(admin_conn: asyncpg.Connection, ids: list[str]) -> list[asyncpg.Record]:
    return await admin_conn.fetch(
        """SELECT p.id, p.name_en, p.allergens, p.may_contain, p.min_age, p.allergen_info_verified, c.path,
                  c.department, p.diet_tags
           FROM products p JOIN categories c ON c.retailer_id = p.retailer_id AND c.id = p.category_id
           WHERE p.id = ANY($1::uuid[])""",
        [uuid.UUID(i) for i in ids],
    )


async def staff_id(admin_conn: asyncpg.Connection, w: RetailerWorld) -> uuid.UUID:
    sid: uuid.UUID = await admin_conn.fetchval(
        "SELECT id FROM staff_users WHERE retailer_id = $1 AND role = 'retailer_admin'", w.id)
    return sid


async def test_need_phrased_search_finds_plumbing(services: Any, world: dict[str, RetailerWorld],
                                                  admin_conn: asyncpg.Connection) -> None:
    res = await search(services, ctx_for(world["demo-mart"]), "my kitchen tap is leaking")
    assert res, "expected plumbing results"
    top = await facts(admin_conn, [r["product_id"] for r in res[:3]])
    assert all(f["path"] == "hardware/plumbing" for f in top)
    assert any(r["match"].startswith("good for: leaking tap") for r in res)
    # every card carries live data, never cost or raw counts
    r0 = res[0]
    assert {"price", "stock", "aisle", "currency", "promoted", "near_expiry"} <= set(r0)
    assert "cost_price" not in r0 and "available" not in r0


async def test_bangla_query_and_honest_empty_result(services: Any, world: dict[str, RetailerWorld],
                                                    admin_conn: asyncpg.Connection) -> None:
    res = await search(services, ctx_for(world["demo-mart"], locale="bn"), "চাল")
    assert res
    assert all(f["path"] == "grocery/rice" for f in await facts(admin_conn, [r["product_id"] for r in res]))
    assert res[0]["display_name"] == res[0]["name_bn"]
    assert await search(services, ctx_for(world["demo-mart"]), "quantum flux capacitor for a spaceship") == []


async def test_allergens_are_hard_filtered(services: Any, world: dict[str, RetailerWorld],
                                           admin_conn: asyncpg.Connection) -> None:
    w = world["demo-mart"]
    plain = await search(services, ctx_for(w), "snacks peanut chocolate nuts biscuits", limit=20)
    plain_facts = await facts(admin_conn, [r["product_id"] for r in plain])
    assert any("peanut" in f["allergens"] or "peanut" in f["may_contain"] for f in plain_facts), \
        "fixture sanity: unfiltered search must contain peanut items"
    safe = await search(services, ctx_for(w, allergens=["peanut"]), "snacks peanut chocolate nuts biscuits",
                        limit=20)
    assert safe, "there are peanut-free snacks"
    for f in await facts(admin_conn, [r["product_id"] for r in safe]):
        assert "peanut" not in f["allergens"] and "peanut" not in f["may_contain"], f["name_en"]
        if f["department"] in ("grocery", "fresh", "baby", "pet"):
            assert f["allergen_info_verified"], f"unverified allergen info suggested: {f['name_en']}"


async def test_age_gate_and_food_only_diet_filter(services: Any, world: dict[str, RetailerWorld],
                                                  admin_conn: asyncpg.Connection) -> None:
    w = world["demo-mart"]
    minor = await search(services, ctx_for(w, age_verified=False), "energy drink", limit=20)
    assert not [f for f in await facts(admin_conn, [r["product_id"] for r in minor]) if f["min_age"]]
    adult = await search(services, ctx_for(w, age_verified=True), "energy drink", limit=20)
    assert [f for f in await facts(admin_conn, [r["product_id"] for r in adult]) if f["min_age"]]
    # halal is enforced for food, but diapers (no diet tags) stay available to a halal household
    halal = ctx_for(w, diet_hard=["halal"])
    diapers = await search(services, halal, "baby diapers")
    assert diapers
    for f in await facts(admin_conn, [r["product_id"] for r in await search(services, halal, "chocolate snacks",
                                                                             limit=20)]):
        if f["department"] in ("grocery", "fresh"):
            assert "halal" in f["diet_tags"]


async def test_retailer_overrides_disable_and_boost(services: Any, world: dict[str, RetailerWorld],
                                                    admin_conn: asyncpg.Connection) -> None:
    w = world["demo-mart"]
    ctx = ctx_for(w)
    before = await search(services, ctx, "leaking tap")
    first, second = uuid.UUID(before[0]["product_id"]), uuid.UUID(before[1]["product_id"])
    admin = await staff_id(admin_conn, w)
    ov = await admin_conn.fetchval(
        "INSERT INTO ai_overrides (retailer_id, product_id, action, created_by) VALUES ($1, $2, 'disable', $3) "
        "RETURNING id", w.id, first, admin)
    try:
        after = await search(services, ctx, "leaking tap")
        assert str(first) not in {r["product_id"] for r in after}
        async with tenant_tx(services.pool, w.id) as conn:
            assert await fetch_products(conn, ctx, [first]) == {}
            assert first in await fetch_products(conn, ctx, [first], ai_only=False)  # still browseable
    finally:
        await admin_conn.execute("DELETE FROM ai_overrides WHERE id = $1", ov)
    last = uuid.UUID(before[-1]["product_id"])
    ov = await admin_conn.fetchval(
        "INSERT INTO ai_overrides (retailer_id, product_id, action, weight, created_by) "
        "VALUES ($1, $2, 'boost', 5, $3) RETURNING id", w.id, last, admin)
    try:
        boosted = await search(services, ctx, "leaking tap")
        assert boosted[0]["product_id"] == str(last)
    finally:
        await admin_conn.execute("DELETE FROM ai_overrides WHERE id = $1", ov)
    await admin_conn.execute("UPDATE products SET ai_suggestible = false WHERE id = $1", second)
    try:
        assert str(second) not in {r["product_id"] for r in await search(services, ctx, "leaking tap")}
    finally:
        await admin_conn.execute("UPDATE products SET ai_suggestible = true WHERE id = $1", second)


async def test_offers_respect_margin_floor_and_disclose_sponsorship(
    services: Any, world: dict[str, RetailerWorld], admin_conn: asyncpg.Connection
) -> None:
    w = world["demo-mart"]
    ctx = ctx_for(w)
    res = await search(services, ctx, "leaking tap")
    pid = uuid.UUID(res[0]["product_id"])
    admin = await staff_id(admin_conn, w)

    async def campaign(min_margin: float, sponsored: bool) -> uuid.UUID:
        cid: uuid.UUID = await admin_conn.fetchval(
            """INSERT INTO campaigns (retailer_id, name, type, status, discount_kind, discount_value,
                                      min_margin_pct, is_sponsored, starts_at, ends_at, created_by)
               VALUES ($1, 'test', 'discount', 'active', 'percent', 5, $2, $3, now() - interval '1 day',
                       now() + interval '1 day', $4) RETURNING id""", w.id, min_margin, sponsored, admin)
        await admin_conn.execute(
            "INSERT INTO campaign_products (retailer_id, campaign_id, product_id) VALUES ($1, $2, $3)",
            w.id, cid, pid)
        return cid

    cid = await campaign(1, True)
    try:
        async with tenant_tx(services.pool, w.id) as conn:
            row = (await fetch_products(conn, ctx, [pid]))[pid]
        assert row["offer_price"] is not None and row["offer_price"] < row["list_price"]
        assert row["is_promoted"] is True
    finally:
        await admin_conn.execute("DELETE FROM campaigns WHERE id = $1", cid)
    cid = await campaign(99, False)   # would sell below the margin floor -> offer not applied
    try:
        async with tenant_tx(services.pool, w.id) as conn:
            row = (await fetch_products(conn, ctx, [pid]))[pid]
        assert row["offer_price"] is None and row["is_promoted"] is False
    finally:
        await admin_conn.execute("DELETE FROM campaigns WHERE id = $1", cid)


async def _rice(admin_conn: asyncpg.Connection, w: RetailerWorld) -> uuid.UUID:
    pid: uuid.UUID = await admin_conn.fetchval(
        """SELECT p.id FROM products p JOIN product_prices pp ON pp.product_id = p.id AND pp.branch_id = $2
           WHERE p.retailer_id = $1 AND p.name_en ILIKE '%Basmati%' ORDER BY pp.list_price DESC LIMIT 1""",
        w.id, w.branches[0])
    return pid


async def test_substitutes_cheaper_and_retailer_rules(services: Any, world: dict[str, RetailerWorld],
                                                      admin_conn: asyncpg.Connection) -> None:
    w = world["demo-mart"]
    ctx = ctx_for(w)
    src = await _rice(admin_conn, w)
    async with tenant_tx(services.pool, w.id) as conn:
        res = await get_substitutes(conn, ctx, src, "cheaper", 5)
    subs = res["substitutes"]
    assert subs, res
    assert all(s["unit_price_change_pct"] < 0 for s in subs if "unit_price_change_pct" in s)
    assert all(s["stock"] != "out" for s in subs)
    admin = await staff_id(admin_conn, w)
    target = uuid.UUID(subs[-1]["product_id"])
    blocked = uuid.UUID(subs[0]["product_id"])
    rules = [
        await admin_conn.fetchval(
            "INSERT INTO substitution_rules (retailer_id, rule_type, source_product_id, target_product_id, created_by)"
            " VALUES ($1, 'prefer_target', $2, $3, $4) RETURNING id", w.id, src, target, admin),
        await admin_conn.fetchval(
            "INSERT INTO substitution_rules (retailer_id, rule_type, source_product_id, target_product_id, created_by)"
            " VALUES ($1, 'block_pair', $2, $3, $4) RETURNING id", w.id, src, blocked, admin),
    ]
    try:
        async with tenant_tx(services.pool, w.id) as conn:
            ruled = (await get_substitutes(conn, ctx, src, "similar", 5))["substitutes"]
        assert ruled[0]["product_id"] == str(target) and ruled[0]["retailer_preferred"]
        assert str(blocked) not in {s["product_id"] for s in ruled}
        rules.append(await admin_conn.fetchval(
            "INSERT INTO substitution_rules (retailer_id, rule_type, source_product_id, created_by)"
            " VALUES ($1, 'never_substitute', $2, $3) RETURNING id", w.id, src, admin))
        async with tenant_tx(services.pool, w.id) as conn:
            never = await get_substitutes(conn, ctx, src, "similar", 5)
        assert never["substitutes"] == [] and "never substituted" in never["note"]
    finally:
        await admin_conn.execute("DELETE FROM substitution_rules WHERE id = ANY($1::uuid[])", rules)


async def test_substitutes_apply_household_safety(services: Any, world: dict[str, RetailerWorld],
                                                  admin_conn: asyncpg.Connection) -> None:
    w = world["demo-mart"]
    src = await admin_conn.fetchval(
        "SELECT id FROM products WHERE retailer_id = $1 AND name_en ILIKE '%Cream Crackers%' LIMIT 1", w.id)
    async with tenant_tx(services.pool, w.id) as conn:
        subs = (await get_substitutes(conn, ctx_for(w, allergens=["peanut", "milk"]), src, "similar", 5))[
            "substitutes"]
    for f in await facts(admin_conn, [s["product_id"] for s in subs]):
        assert not ({"peanut", "milk"} & (set(f["allergens"]) | set(f["may_contain"]))), f["name_en"]


async def test_quantity_uses_seeded_rates_and_profile(services: Any, world: dict[str, RetailerWorld],
                                                      admin_conn: asyncpg.Connection) -> None:
    w = world["demo-mart"]
    pid = await admin_conn.fetchval(
        "SELECT id FROM products WHERE retailer_id = $1 AND name_en ILIKE '%Miniket%' AND unit_size = 5 "
        "AND unit = 'kg' LIMIT 1", w.id)
    assert pid is not None
    async with tenant_tx(services.pool, w.id) as conn:
        est = await estimate_items(conn, ctx_for(w), [{"product_id": pid, "days": 7, "adults": 4, "children": 0}])
    # 4 adults * 350 g * 7 days = 9.8 kg -> two 5 kg bags
    assert est[0]["quantity"] == 2 and est[0]["need"] == "9800 g"


async def test_ai_queries_are_tenant_isolated(services: Any, world: dict[str, RetailerWorld],
                                              admin_conn: asyncpg.Connection) -> None:
    a, b = world["demo-mart"], world["city-grocer"]
    b_product = await admin_conn.fetchval("SELECT id FROM products WHERE retailer_id = $1 LIMIT 1", b.id)
    ctx_a = ctx_for(a)
    async with tenant_tx(services.pool, a.id) as conn:
        assert await fetch_products(conn, ctx_a, [b_product]) == {}
        assert (await get_substitutes(conn, ctx_a, b_product, "similar", 5))["substitutes"] == []
    # Even a forged context (A's GUC, B's retailer id in the query) sees nothing: RLS blocks it.
    forged = AiContext(retailer_id=b.id, branch_id=b.branches[0])
    async with tenant_tx(services.pool, a.id) as conn:
        assert await fetch_products(conn, forged, [b_product]) == {}
        assert await hybrid_search(conn, forged, services.embedder, query="rice") == []
    a_ids = {r["product_id"] for r in await search(services, ctx_a, "rice", limit=20)}
    b_ids = {str(r["id"]) for r in await admin_conn.fetch("SELECT id FROM products WHERE retailer_id = $1", b.id)}
    assert a_ids and not (a_ids & b_ids)
