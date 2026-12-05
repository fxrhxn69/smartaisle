"""Inventory management, POS CSV import, RBAC, masked customers and audited unmasking."""

from __future__ import annotations

from tests.conftest import login_shopper, login_staff, product_id


async def test_staff_adjusts_stock_in_own_branch(client, admin_conn, world) -> None:
    w = world["demo-mart"]
    h = await login_staff(client, "demo-mart", "staff")
    pid = await product_id(admin_conn, w.id, "Nodi Masoor Dal 2kg")
    r = await client.patch(f"/v1/admin/inventory/{w.staff_branch}/{pid}", json={"qty_on_hand": 42}, headers=h)
    assert r.status_code == 204, r.text
    assert await admin_conn.fetchval(
        "SELECT qty_on_hand FROM inventory WHERE branch_id = $1 AND product_id = $2", w.staff_branch, pid) == 42
    mv = await admin_conn.fetchrow(
        "SELECT delta, reason FROM stock_movements WHERE product_id = $1 ORDER BY id DESC LIMIT 1", pid)
    assert mv["reason"] == "manual_count"
    assert await admin_conn.fetchval(
        "SELECT count(*) FROM audit_logs WHERE action = 'inventory.update' AND entity_id = $1", pid) >= 1


async def test_staff_role_and_branch_restrictions(client, admin_conn, world) -> None:
    w = world["demo-mart"]
    h = await login_staff(client, "demo-mart", "staff")
    pid = await product_id(admin_conn, w.id, "Nodi Masoor Dal 1kg")
    other = next(b for b in w.branches if b != w.staff_branch)
    r = await client.patch(f"/v1/admin/inventory/{other}/{pid}", json={"qty_on_hand": 1}, headers=h)
    assert r.status_code == 403
    r = await client.get("/v1/admin/inventory", params={"branch_id": str(other)}, headers=h)
    assert r.status_code == 403
    r = await client.patch(f"/v1/admin/inventory/{w.staff_branch}/{pid}", json={"aisle": "Z9"}, headers=h)
    assert r.status_code == 403  # locations are manager-only
    r = await client.patch(f"/v1/admin/inventory/{w.staff_branch}/{pid}", json={"qty_on_hand": -1}, headers=h)
    assert r.status_code == 422


async def test_inventory_list_filters(client, world) -> None:
    w = world["demo-mart"]
    h = await login_staff(client, "demo-mart", "manager")
    r = await client.get("/v1/admin/inventory", params={"branch_id": str(w.branches[2]), "status": "out",
                                                         "limit": 200}, headers=h)
    assert r.status_code == 200
    items = r.json()["items"]
    assert items and all(i["stock_status"] == "out" and float(i["available"]) <= 0 for i in items)
    r = await client.get("/v1/admin/inventory", params={"branch_id": str(w.branches[2]), "near_expiry_days": 3},
                         headers=h)
    assert all(i["nearest_expiry"] for i in r.json()["items"])


async def test_pos_csv_import(client, admin_conn, world) -> None:
    w = world["demo-mart"]
    code = await admin_conn.fetchval("SELECT code FROM branches WHERE id = $1", w.branches[0])
    sku = await admin_conn.fetchval(
        "SELECT sku FROM products WHERE retailer_id = $1 AND name_en = 'Golden Field Basmati Rice 5kg'", w.id)
    csv = (f"sku,branch_code,qty_on_hand,list_price,cost_price,aisle\n"
           f"{sku},{code},77,999,700,G9\n"
           f"NOPE-1,{code},5,,,\n"
           f"{sku},{code},abc,,,\n").encode()
    staff = await login_staff(client, "demo-mart", "staff")
    r = await client.post("/v1/admin/pos/import", content=csv, headers={**staff, "Content-Type": "text/csv"})
    assert r.status_code == 403
    mgr = await login_staff(client, "demo-mart", "manager")
    r = await client.post("/v1/admin/pos/import", content=csv, headers={**mgr, "Content-Type": "application/json"})
    assert r.status_code == 415
    r = await client.post("/v1/admin/pos/import", content=csv, headers={**mgr, "Content-Type": "text/csv"})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["upserted"] == 1 and res["price_changes"] == 1 and len(res["errors"]) == 2
    row = await admin_conn.fetchrow(
        """SELECT i.qty_on_hand, i.aisle FROM inventory i JOIN products p ON p.id = i.product_id
           WHERE p.sku = $1 AND i.branch_id = $2""", sku, w.branches[0])
    assert row["qty_on_hand"] == 77 and row["aisle"] == "G9"
    prices = await admin_conn.fetch(
        """SELECT list_price, valid_to FROM product_prices pp JOIN products p ON p.id = pp.product_id
           WHERE p.sku = $1 AND pp.branch_id = $2 ORDER BY valid_from""", sku, w.branches[0])
    assert prices[-1]["list_price"] == 999 and prices[-1]["valid_to"] is None
    assert prices[-2]["valid_to"] is not None  # previous price closed, history kept
    status = await admin_conn.fetchval("SELECT status FROM pos_sync_runs WHERE id = $1", res["run_id"])
    assert status == "partial"


async def test_staff_management_rbac(client, admin_conn) -> None:
    body = {"email": "new.picker@demo-mart.example", "full_name": "New Picker",
            "password": "a-long-password-123", "role": "staff"}
    for role in ("staff", "manager"):
        r = await client.post("/v1/admin/staff", json=body, headers=await login_staff(client, "demo-mart", role))
        assert r.status_code == 403
    admin = await login_staff(client, "demo-mart", "retailer_admin")
    r = await client.post("/v1/admin/staff", json={**body, "password": "short"}, headers=admin)
    assert r.status_code == 422
    r = await client.post("/v1/admin/staff", json=body, headers=admin)
    assert r.status_code == 201
    new_id = r.json()["id"]
    assert (await client.post("/v1/admin/staff", json=body, headers=admin)).status_code == 409
    login = await client.post("/v1/auth/staff/login", json={
        "retailer_slug": "demo-mart", "email": body["email"], "password": body["password"]})
    refresh = login.json()["refresh_token"]
    r = await client.patch(f"/v1/admin/staff/{new_id}", json={"role": "manager"}, headers=admin)
    assert r.status_code == 200 and r.json()["role"] == "manager"
    # privilege change revokes existing sessions
    assert (await client.post("/v1/auth/refresh", json={"refresh_token": refresh})).status_code == 401
    me_id = await admin_conn.fetchval("SELECT id FROM staff_users WHERE email = 'admin@demo-mart.example'")
    r = await client.patch(f"/v1/admin/staff/{me_id}", json={"role": "staff"}, headers=admin)
    assert r.status_code == 422


async def test_customers_masked_and_unmask_is_audited(client, services, admin_conn) -> None:
    s = await login_shopper(client, services)
    mgr = await login_staff(client, "demo-mart", "manager")
    r = await client.get("/v1/admin/customers", params={"limit": 200}, headers=mgr)
    me = next(c for c in r.json()["items"] if c["id"] == str(s.shopper_id))
    assert me["phone_masked"] == "*******" + s.phone[-4:]
    assert s.phone not in r.text and s.phone[1:] not in r.text
    r = await client.post(f"/v1/admin/customers/{s.shopper_id}/unmask",
                          json={"reason": "customer called about order"}, headers=mgr)
    assert r.status_code == 403
    admin = await login_staff(client, "demo-mart", "retailer_admin")
    r = await client.post(f"/v1/admin/customers/{s.shopper_id}/unmask", json={"reason": "x"}, headers=admin)
    assert r.status_code == 422  # reason required
    r = await client.post(f"/v1/admin/customers/{s.shopper_id}/unmask",
                          json={"reason": "customer called about order"}, headers=admin)
    assert r.status_code == 200 and r.json()["phone"] == s.phone
    log = await admin_conn.fetchrow(
        "SELECT reason, actor_type FROM audit_logs WHERE action = 'pii.unmask' AND entity_id = $1", s.shopper_id)
    assert log["reason"] == "customer called about order" and log["actor_type"] == "staff"
    r = await client.get("/v1/admin/audit-logs", params={"action": "pii.unmask"}, headers=admin)
    assert any(e["entity_id"] == str(s.shopper_id) for e in r.json())
    assert s.phone not in r.text  # audit log never contains the phone itself
