"""Multi-tenant isolation: Retailer A can never read or write Retailer B's data.

Proven at three layers: database RLS (as the real app role), composite foreign keys, and the API.
"""

from __future__ import annotations

import uuid

import asyncpg
import jwt
import pytest

from tests.conftest import Db, login_shopper, login_staff, product_id

GLOBAL_TABLES = {"retailers", "allergens", "platform_admins", "schema_migrations"}


async def test_every_tenant_table_has_forced_rls_and_policy(admin_conn: asyncpg.Connection) -> None:
    rows = await admin_conn.fetch(
        """SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
                  EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid) AS has_policy,
                  EXISTS (SELECT 1 FROM information_schema.columns col
                          WHERE col.table_schema = 'public' AND col.table_name = c.relname
                            AND col.column_name = 'retailer_id') AS has_rid
           FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = 'public' AND c.relkind = 'r'"""
    )
    assert len(rows) > 50
    for r in rows:
        if r["relname"] in GLOBAL_TABLES:
            continue
        assert r["has_rid"], f"{r['relname']} lacks retailer_id"
        assert r["relrowsecurity"] and r["relforcerowsecurity"] and r["has_policy"], r["relname"]


async def test_rls_at_database_level_as_app_role(db: Db, world: dict) -> None:
    a, b = world["demo-mart"], world["city-grocer"]
    conn = await asyncpg.connect(db.app_dsn)
    try:
        assert not await conn.fetchval("SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user")
        # No tenant context: nothing visible.
        assert await conn.fetchval("SELECT count(*) FROM products") == 0
        assert await conn.fetchval("SELECT count(*) FROM retailers") == 0
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.retailer_id', $1, true)", str(a.id))
            total = await conn.fetchval("SELECT count(*) FROM products")
            assert total >= 300
            assert await conn.fetchval("SELECT count(*) FROM products WHERE retailer_id = $1", b.id) == 0
            assert await conn.fetchval("SELECT count(DISTINCT retailer_id) FROM inventory") == 1
            assert await conn.fetchval("SELECT count(*) FROM retailers") == 1
            # Even an explicit cross-tenant UPDATE touches zero rows.
            res = await conn.execute("UPDATE products SET name_en = 'pwned' WHERE retailer_id = $1", b.id)
            assert res == "UPDATE 0"
        # Writing a row for another tenant is rejected by the RLS WITH CHECK clause.
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.retailer_id', $1, true)", str(a.id))
                await conn.execute(
                    "INSERT INTO brands (retailer_id, name) VALUES ($1, 'Injected')", b.id)
        # GUC is transaction-local: it does not leak to the next transaction on the same connection.
        assert await conn.fetchval("SELECT count(*) FROM products") == 0
    finally:
        await conn.close()


async def test_audit_log_is_append_only_for_app_role(db: Db, world: dict) -> None:
    conn = await asyncpg.connect(db.app_dsn)
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.retailer_id', $1, true)", str(world["demo-mart"].id))
                await conn.execute("DELETE FROM audit_logs")
    finally:
        await conn.close()


async def test_composite_fk_blocks_cross_tenant_reference(admin_conn: asyncpg.Connection, world: dict) -> None:
    a, b = world["demo-mart"], world["city-grocer"]
    b_product = await product_id(admin_conn, b.id, "%Miniket Rice 1kg%")
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        # Even with RLS bypassed, an A-branch row cannot reference a B product.
        await admin_conn.execute(
            "INSERT INTO inventory (retailer_id, branch_id, product_id) VALUES ($1, $2, $3)",
            a.id, a.branches[0], b_product,
        )


async def test_api_shopper_cannot_read_other_tenant_product(client, services, admin_conn, world) -> None:
    a, b = world["demo-mart"], world["city-grocer"]
    s = await login_shopper(client, services, "demo-mart")
    b_product = await product_id(admin_conn, b.id, "%Miniket Rice 1kg%")
    for branch in (a.branches[0], b.branches[0]):
        r = await client.get(f"/v1/catalogue/products/{b_product}", params={"branch_id": str(branch)},
                             headers=s.headers)
        assert r.status_code == 404
    r = await client.get("/v1/catalogue/products", params={"branch_id": str(b.branches[0]), "q": "rice"},
                         headers=s.headers)
    assert r.status_code == 404
    r = await client.get("/v1/branches", headers=s.headers)
    assert {x["id"] for x in r.json()} == {str(x) for x in a.branches}


async def test_api_staff_cannot_reach_other_tenant(client, world) -> None:
    b = world["city-grocer"]
    h = await login_staff(client, "demo-mart", "retailer_admin")
    r = await client.get("/v1/admin/inventory", params={"branch_id": str(b.branches[0])}, headers=h)
    assert r.status_code == 404
    r = await client.patch(f"/v1/admin/inventory/{b.branches[0]}/{uuid.uuid4()}", json={"qty_on_hand": 1},
                           headers=h)
    assert r.status_code == 404


async def test_customer_lists_are_tenant_scoped(client, services, world) -> None:
    sb = await login_shopper(client, services, "city-grocer")
    h = await login_staff(client, "demo-mart", "retailer_admin")
    ids = set()
    offset = 0
    while True:
        r = await client.get("/v1/admin/customers", params={"limit": 200, "offset": offset}, headers=h)
        page = r.json()
        ids |= {c["id"] for c in page["items"]}
        if not page["has_more"]:
            break
        offset += 200
    assert str(sb.shopper_id) not in ids
    r = await client.post(f"/v1/admin/customers/{sb.shopper_id}/unmask",
                          json={"reason": "cross-tenant probe attempt"}, headers=h)
    assert r.status_code == 404


async def test_same_phone_is_separate_account_per_retailer(client, services) -> None:
    from tests.conftest import new_phone
    phone = new_phone()
    a = await login_shopper(client, services, "demo-mart", phone=phone)
    await services.redis.flushall()
    b = await login_shopper(client, services, "city-grocer", phone=phone)
    assert a.shopper_id != b.shopper_id


async def test_forged_tokens_rejected(client, services, settings, world) -> None:
    s = await login_shopper(client, services, "demo-mart")
    claims = jwt.decode(s.access, options={"verify_signature": False})
    claims["rid"] = str(world["city-grocer"].id)
    forged = jwt.encode(claims, "not-the-real-secret-" + "z" * 32, algorithm="HS256")
    r = await client.get("/v1/me", headers={"Authorization": f"Bearer {forged}", "X-Device-Id": s.device})
    assert r.status_code == 401
    none_alg = jwt.encode(claims, key="", algorithm="none")
    r = await client.get("/v1/me", headers={"Authorization": f"Bearer {none_alg}", "X-Device-Id": s.device})
    assert r.status_code == 401
    # A shopper token cannot be used on staff endpoints.
    r = await client.get("/v1/admin/inventory", params={"branch_id": str(world["demo-mart"].branches[0])},
                         headers=s.headers)
    assert r.status_code == 403
