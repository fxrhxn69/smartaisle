"""Phase 3 commerce: white-label config, list editing (versions, household access, allergen warnings, age
gate), fulfilment slots, idempotent checkout with stock reservation, cancellation, shopper-approved
substitutions (safety + expiry), reorder, and tenant/branch isolation for all of it."""

from __future__ import annotations

import uuid
from typing import Any

import asyncpg
import httpx

from .conftest import RetailerWorld, ShopperSession, login_shopper, login_staff, product_id
from .test_assistant import shopper_with_profile


async def stock(conn: asyncpg.Connection, rid: uuid.UUID, branch: uuid.UUID, name_like: str,
                on_hand: int = 20) -> uuid.UUID:
    pid = await product_id(conn, rid, name_like)
    await conn.execute(
        """INSERT INTO inventory (retailer_id, branch_id, product_id, qty_on_hand, qty_reserved, aisle)
           VALUES ($1, $2, $3, $4, 0, 'A1')
           ON CONFLICT (retailer_id, branch_id, product_id) DO UPDATE SET qty_on_hand = $4, qty_reserved = 0""",
        rid, branch, pid, on_hand,
    )
    return pid


async def reserved(conn: asyncpg.Connection, rid: uuid.UUID, branch: uuid.UUID, pid: uuid.UUID) -> float:
    return float(await conn.fetchval(
        "SELECT qty_reserved FROM inventory WHERE retailer_id = $1 AND branch_id = $2 AND product_id = $3",
        rid, branch, pid))


async def add(client: httpx.AsyncClient, s: ShopperSession, branch: uuid.UUID, pid: uuid.UUID,
              qty: float = 1) -> httpx.Response:
    return await client.post("/v1/lists/active/items", json={"branch_id": str(branch), "product_id": str(pid),
                                                              "quantity": qty}, headers=s.headers)


async def first_slot(client: httpx.AsyncClient, s: ShopperSession, branch: uuid.UUID, kind: str = "pickup") -> str:
    r = await client.get("/v1/fulfilment/slots", params={"branch_id": str(branch), "kind": kind}, headers=s.headers)
    assert r.status_code == 200, r.text
    assert r.json()["slots"], "expected open slots"
    return str(r.json()["slots"][-1]["slot_id"])  # last = furthest out, always > lead time


async def checkout(client: httpx.AsyncClient, s: ShopperSession, list_id: str, slot: str, key: str | None = None,
                   **kw: Any) -> httpx.Response:
    body = {"list_id": list_id, "fulfilment": "pickup", "slot_id": slot, "payment_method": "pay_at_counter", **kw}
    return await client.post("/v1/orders", json=body,
                             headers={**s.headers, "Idempotency-Key": key or uuid.uuid4().hex})


async def placed_order(client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, w: RetailerWorld,
                       qty: int = 2, **profile: Any) -> tuple[ShopperSession, dict[str, Any], uuid.UUID]:
    s = await shopper_with_profile(client, services, **profile)
    pid = await stock(admin_conn, w.id, w.staff_branch, "%Miniket Rice%")
    r = await add(client, s, w.staff_branch, pid, qty)
    assert r.status_code == 200, r.text
    r = await checkout(client, s, r.json()["list"]["list_id"], await first_slot(client, s, w.staff_branch))
    assert r.status_code == 201, r.text
    return s, r.json(), pid


# ----------------------------------------------------------------------------- tenant config

async def test_tenant_config_is_public_and_display_safe(client: httpx.AsyncClient) -> None:
    r = await client.get("/v1/tenant", headers={"X-Retailer-Slug": "demo-mart"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["slug"] == "demo-mart" and body["branding"]["primary_color"].startswith("#")
    assert {"peanut", "milk"} <= {a["code"] for a in body["allergens"]}
    assert "settings" not in body and "id" not in body
    assert (await client.get("/v1/tenant", headers={"X-Retailer-Slug": "nope"})).status_code == 404


# ----------------------------------------------------------------------------- lists

async def test_list_edit_with_optimistic_versioning(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    pid = await stock(admin_conn, w.id, w.branches[0], "%Masoor Dal%")
    r = await add(client, s, w.branches[0], pid, 2)
    assert r.status_code == 200, r.text
    lst = r.json()["list"]
    assert lst["items"][0]["quantity"] == 2 and lst["items"][0]["source"] == "browse"
    assert lst["estimated_total"] > 0 and lst["items"][0]["aisle"]
    lid, v = lst["list_id"], lst["version"]

    stale = await client.patch(f"/v1/lists/{lid}/items/{pid}", json={"quantity": 5, "expected_version": v - 1},
                               headers=s.headers)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "version_conflict"
    ok = await client.patch(f"/v1/lists/{lid}/items/{pid}", json={"checked": True, "quantity": 3,
                                                                  "expected_version": v}, headers=s.headers)
    assert ok.status_code == 200 and ok.json()["version"] == v + 1
    assert ok.json()["items"][0]["checked"] and ok.json()["items"][0]["quantity"] == 3
    d = await client.delete(f"/v1/lists/{lid}/items/{pid}", headers=s.headers)
    assert d.status_code == 200 and d.json()["items"] == []
    assert (await client.delete(f"/v1/lists/{lid}/items/{pid}", headers=s.headers)).status_code == 404


async def test_browse_add_allergen_warns_and_audits(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s = await shopper_with_profile(client, services, allergens=["peanut"])
    pid = await stock(admin_conn, w.id, w.branches[0], "%Salted Peanuts%")
    r = await add(client, s, w.branches[0], pid)
    assert r.status_code == 200, r.text
    assert r.json()["allergen_warning"] == ["peanut"]
    assert r.json()["list"]["items"][0]["allergen_warning"] == ["peanut"]
    n = await admin_conn.fetchval(
        "SELECT count(*) FROM audit_logs WHERE retailer_id = $1 AND actor_id = $2 AND action = 'list.allergen_override'",
        w.id, s.shopper_id)
    assert n == 1


async def test_age_restricted_product_cannot_be_added_until_verified(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    pid = await stock(admin_conn, w.id, w.branches[0], "%Energy Drink%")
    r = await add(client, s, w.branches[0], pid)
    assert r.status_code == 403 and r.json()["error"]["code"] == "age_restricted"
    await admin_conn.execute("UPDATE shoppers SET age_verified_at = now() WHERE retailer_id = $1 AND id = $2",
                             w.id, s.shopper_id)
    assert (await add(client, s, w.branches[0], pid)).status_code == 200


async def test_lists_are_private_to_owner_and_household(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    a = await shopper_with_profile(client, services)
    pid = await stock(admin_conn, w.id, w.branches[0], "%Masoor Dal%")
    lid = (await add(client, a, w.branches[0], pid)).json()["list"]["list_id"]
    stranger = await login_shopper(client, services)
    other_tenant = await login_shopper(client, services, "city-grocer")
    for s in (stranger, other_tenant):
        assert (await client.get(f"/v1/lists/{lid}", headers=s.headers)).status_code == 404
        r = await client.patch(f"/v1/lists/{lid}/items/{pid}", json={"quantity": 9}, headers=s.headers)
        assert r.status_code == 404
    # A household member (editor) can edit the shared list.
    hid = await admin_conn.fetchval("SELECT household_id FROM shopping_lists WHERE id = $1", uuid.UUID(lid))
    assert hid is not None
    await admin_conn.execute("INSERT INTO household_members (retailer_id, household_id, shopper_id, role) "
                             "VALUES ($1, $2, $3, 'editor')", w.id, hid, stranger.shopper_id)
    r = await client.patch(f"/v1/lists/{lid}/items/{pid}", json={"quantity": 4}, headers=stranger.headers)
    assert r.status_code == 200 and r.json()["items"][0]["quantity"] == 4


# ----------------------------------------------------------------------------- slots + checkout

async def test_slots_only_for_supported_kinds(
    client: httpx.AsyncClient, services: Any, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    r = await client.get("/v1/fulfilment/slots", params={"branch_id": str(w.branches[0]), "kind": "delivery"},
                         headers=s.headers)
    assert r.status_code == 200 and len(r.json()["slots"]) >= 10
    assert all(x["free"] > 0 for x in r.json()["slots"])
    r = await client.get("/v1/fulfilment/slots", params={"branch_id": str(w.branches[0]), "kind": "in_store"},
                         headers=s.headers)
    assert r.status_code == 422
    other = world["city-grocer"].branches[0]
    r = await client.get("/v1/fulfilment/slots", params={"branch_id": str(other), "kind": "pickup"},
                         headers=s.headers)
    assert r.status_code == 404


async def test_checkout_reserves_stock_and_is_idempotent(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    pid = await stock(admin_conn, w.id, w.staff_branch, "%Miniket Rice%", on_hand=10)
    lst = (await add(client, s, w.staff_branch, pid, 3)).json()["list"]
    slot = await first_slot(client, s, w.staff_branch)
    booked = await admin_conn.fetchval("SELECT booked FROM fulfilment_slots WHERE id = $1", uuid.UUID(slot))
    key = uuid.uuid4().hex
    r = await checkout(client, s, lst["list_id"], slot, key)
    assert r.status_code == 201, r.text
    o = r.json()
    assert o["status"] == "confirmed" and o["order_no"].count("-") == 2
    assert o["total"] == lst["estimated_total"] and o["items"][0]["quantity"] == 3
    assert await reserved(admin_conn, w.id, w.staff_branch, pid) == 3
    assert await admin_conn.fetchval("SELECT booked FROM fulfilment_slots WHERE id = $1", uuid.UUID(slot)) == booked + 1

    again = await checkout(client, s, lst["list_id"], slot, key)
    assert again.status_code == 200 and again.json()["order_id"] == o["order_id"]
    assert await reserved(admin_conn, w.id, w.staff_branch, pid) == 3

    oid = uuid.UUID(o["order_id"])
    tasks = {r["type"] for r in await admin_conn.fetch("SELECT type::text FROM staff_tasks WHERE order_id = $1", oid)}
    assert tasks == {"pick"}
    pay = await admin_conn.fetchrow("SELECT gateway, status::text, amount FROM payments WHERE order_id = $1", oid)
    assert pay["gateway"] == "counter" and float(pay["amount"]) == o["total"]
    assert await admin_conn.fetchval("SELECT status::text FROM shopping_lists WHERE id = $1",
                                     uuid.UUID(lst["list_id"])) == "ordered"
    # The ordered list is frozen.
    r = await client.post(f"/v1/lists/{lst['list_id']}/items", json={"product_id": str(pid)}, headers=s.headers)
    assert r.status_code == 409
    mine = (await client.get("/v1/orders", headers=s.headers)).json()["orders"]
    assert [m["order_id"] for m in mine] == [o["order_id"]]


async def test_checkout_rolls_back_when_stock_is_short(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    pid = await stock(admin_conn, w.id, w.staff_branch, "%Miniket Rice%", on_hand=1)
    lst = (await add(client, s, w.staff_branch, pid, 3)).json()["list"]
    slot = await first_slot(client, s, w.staff_branch)
    booked = await admin_conn.fetchval("SELECT booked FROM fulfilment_slots WHERE id = $1", uuid.UUID(slot))
    r = await checkout(client, s, lst["list_id"], slot)
    assert r.status_code == 409 and r.json()["error"]["code"] == "items_unavailable"
    assert r.json()["error"]["details"]["items"][0]["reason"] == "out_of_stock"
    assert await reserved(admin_conn, w.id, w.staff_branch, pid) == 0
    assert await admin_conn.fetchval("SELECT booked FROM fulfilment_slots WHERE id = $1", uuid.UUID(slot)) == booked
    assert await admin_conn.fetchval("SELECT count(*) FROM orders WHERE shopper_id = $1", s.shopper_id) == 0
    assert (await client.get(f"/v1/lists/{lst['list_id']}", headers=s.headers)).json()["status"] == "active"


async def test_delivery_address_is_encrypted_and_owner_only(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    pid = await stock(admin_conn, w.id, w.staff_branch, "%Miniket Rice%")
    lst = (await add(client, s, w.staff_branch, pid)).json()["list"]
    slot = await first_slot(client, s, w.staff_branch, "delivery")
    r = await checkout(client, s, lst["list_id"], slot, fulfilment="delivery", payment_method="cash_on_delivery")
    assert r.status_code == 422 and r.json()["error"]["code"] == "address_required"
    addr = "House 12, Road 5, Dhanmondi, Dhaka"
    r = await checkout(client, s, lst["list_id"], slot, fulfilment="delivery", payment_method="cash_on_delivery",
                       delivery_address=addr)
    assert r.status_code == 201, r.text
    o = r.json()
    assert o["delivery_address"] == addr and o["delivery_fee"] == 60
    assert o["total"] == round(o["subtotal"] + 60, 2)
    raw = await admin_conn.fetchval("SELECT delivery_address_enc FROM orders WHERE id = $1", uuid.UUID(o["order_id"]))
    assert b"Dhanmondi" not in raw
    staff = await login_staff(client, "demo-mart", "staff")
    sd = await client.get(f"/v1/admin/orders/{o['order_id']}", headers=staff)
    assert sd.status_code == 200 and sd.json()["delivery_address"] is None


async def test_cancel_releases_stock_and_slot(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s, o, pid = await placed_order(client, services, admin_conn, w, qty=2)
    slot = await admin_conn.fetchval("SELECT slot_id FROM orders WHERE id = $1", uuid.UUID(o["order_id"]))
    booked = await admin_conn.fetchval("SELECT booked FROM fulfilment_slots WHERE id = $1", slot)
    stranger = await login_shopper(client, services)
    assert (await client.post(f"/v1/orders/{o['order_id']}/cancel", headers=stranger.headers)).status_code == 404
    r = await client.post(f"/v1/orders/{o['order_id']}/cancel", headers=s.headers)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert await reserved(admin_conn, w.id, w.staff_branch, pid) == 0
    assert await admin_conn.fetchval("SELECT booked FROM fulfilment_slots WHERE id = $1", slot) == booked - 1
    assert (await client.post(f"/v1/orders/{o['order_id']}/cancel", headers=s.headers)).status_code == 409


# ----------------------------------------------------------------------------- substitutions

async def test_substitution_needs_shopper_approval_and_respects_allergens(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s, o, rice = await placed_order(client, services, admin_conn, w, qty=2, allergens=["peanut"])
    staff = await login_staff(client, "demo-mart", "staff")
    item = o["items"][0]["item_id"]
    base = f"/v1/admin/orders/{o['order_id']}/items/{item}"

    sugg = await client.get(f"{base}/substitutes", headers=staff)
    assert sugg.status_code == 200, sugg.text

    peanuts = await stock(admin_conn, w.id, w.staff_branch, "%Salted Peanuts%")
    r = await client.post(f"{base}/substitute", json={"product_id": str(peanuts)}, headers=staff)
    assert r.status_code == 422 and r.json()["error"]["code"] == "unsafe_or_unavailable"

    dal = await stock(admin_conn, w.id, w.staff_branch, "%Masoor Dal%")
    r = await client.post(f"{base}/substitute", json={"product_id": str(dal), "quantity": 2,
                                                      "reason": "Rice out of stock"}, headers=staff)
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "awaiting_substitution"
    assert await reserved(admin_conn, w.id, w.staff_branch, rice) == 0
    assert await reserved(admin_conn, w.id, w.staff_branch, dal) == 2

    mine = (await client.get(f"/v1/orders/{o['order_id']}", headers=s.headers)).json()
    sub = mine["substitutions"][0]
    assert sub["status"] == "proposed" and sub["reason"] == "Rice out of stock"
    stranger = await login_shopper(client, services)
    r = await client.post(f"/v1/orders/{o['order_id']}/substitutions/{sub['substitution_id']}/decision",
                          json={"approve": True}, headers=stranger.headers)
    assert r.status_code == 404
    r = await client.post(f"/v1/orders/{o['order_id']}/substitutions/{sub['substitution_id']}/decision",
                          json={"approve": True}, headers=s.headers)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "picking" and d["items"][0]["status"] == "substituted"
    assert d["total"] == round(o["total"] + sub["price_diff"], 2)
    r = await client.post(f"/v1/orders/{o['order_id']}/substitutions/{sub['substitution_id']}/decision",
                          json={"approve": False}, headers=s.headers)
    assert r.status_code == 409


async def test_unanswered_substitution_expires_as_rejected(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s, o, _ = await placed_order(client, services, admin_conn, w)
    staff = await login_staff(client, "demo-mart", "staff")
    dal = await stock(admin_conn, w.id, w.staff_branch, "%Masoor Dal%")
    r = await client.post(f"/v1/admin/orders/{o['order_id']}/items/{o['items'][0]['item_id']}/substitute",
                          json={"product_id": str(dal)}, headers=staff)
    assert r.status_code == 201, r.text
    sid = r.json()["substitutions"][0]["substitution_id"]
    await admin_conn.execute("UPDATE order_substitutions SET expires_at = now() - interval '1 minute' WHERE id = $1",
                             uuid.UUID(sid))
    d = (await client.get(f"/v1/orders/{o['order_id']}", headers=s.headers)).json()
    assert d["substitutions"][0]["status"] == "expired" and d["status"] == "picking"
    assert d["total"] == d["delivery_fee"]  # nothing left to charge for that line
    assert await reserved(admin_conn, w.id, w.staff_branch, dal) == 0
    r = await client.post(f"/v1/orders/{o['order_id']}/substitutions/{sid}/decision", json={"approve": True},
                          headers=s.headers)
    assert r.status_code == 409 and r.json()["error"]["code"] == "substitution_expired"


async def test_no_substitutions_policy_is_enforced(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    pid = await stock(admin_conn, w.id, w.staff_branch, "%Miniket Rice%")
    lst = (await add(client, s, w.staff_branch, pid)).json()["list"]
    o = (await checkout(client, s, lst["list_id"], await first_slot(client, s, w.staff_branch),
                        sub_policy="no_substitutions")).json()
    staff = await login_staff(client, "demo-mart", "staff")
    dal = await stock(admin_conn, w.id, w.staff_branch, "%Masoor Dal%")
    r = await client.post(f"/v1/admin/orders/{o['order_id']}/items/{o['items'][0]['item_id']}/substitute",
                          json={"product_id": str(dal)}, headers=staff)
    assert r.status_code == 409 and r.json()["error"]["code"] == "substitutions_declined"


# ----------------------------------------------------------------------------- reorder + isolation

async def test_one_tap_reorder_revalidates_onto_active_list(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    s, o, pid = await placed_order(client, services, admin_conn, w, qty=2)
    r = await client.post(f"/v1/orders/{o['order_id']}/reorder", headers=s.headers)
    assert r.status_code == 200, r.text
    lst = r.json()["list"]
    assert lst["status"] == "active" and lst["list_id"] != o.get("list_id")
    assert lst["items"][0]["product_id"] == str(pid) and lst["items"][0]["source"] == "reorder"
    assert lst["items"][0]["quantity"] == 2 and r.json()["skipped"] == []


async def test_orders_are_isolated_across_tenants_and_branches(
    client: httpx.AsyncClient, services: Any, admin_conn: asyncpg.Connection, world: dict[str, RetailerWorld],
) -> None:
    w = world["demo-mart"]
    _, o, _ = await placed_order(client, services, admin_conn, w)
    other = await login_shopper(client, services, "city-grocer")
    assert (await client.get(f"/v1/orders/{o['order_id']}", headers=other.headers)).status_code == 404
    assert (await client.post(f"/v1/orders/{o['order_id']}/reorder", headers=other.headers)).status_code == 404
    cg_admin = await login_staff(client, "city-grocer", "retailer_admin")
    assert (await client.get(f"/v1/admin/orders/{o['order_id']}", headers=cg_admin)).status_code == 404

    # Branch-scoped staff cannot see another branch's orders.
    staff = await login_staff(client, "demo-mart", "staff")
    elsewhere = next(b for b in w.branches if b != w.staff_branch)
    r = await client.get("/v1/admin/orders", params={"branch_id": str(elsewhere)}, headers=staff)
    assert r.status_code == 403
    r = await client.get("/v1/admin/orders", params={"branch_id": str(w.staff_branch)}, headers=staff)
    assert r.status_code == 200 and o["order_id"] in {x["order_id"] for x in r.json()["orders"]}
    assert all("phone" not in x for x in r.json()["orders"])
