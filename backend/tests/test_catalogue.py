"""Catalogue search, stock status, and SAFETY-CRITICAL allergen / age filtering."""

from __future__ import annotations

import uuid

from tests.conftest import login_shopper, login_staff, product_id


async def _search(client, headers, branch, **params):
    r = await client.get("/v1/catalogue/products", params={"branch_id": str(branch), **params}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _set_allergies(admin_conn, rid, shopper_id, allergens: list[str]) -> None:
    hid = uuid.uuid4()
    await admin_conn.execute(
        "INSERT INTO households (id, retailer_id, owner_shopper_id) VALUES ($1, $2, $3)", hid, rid, shopper_id)
    await admin_conn.execute(
        "INSERT INTO household_members (retailer_id, household_id, shopper_id, role) VALUES ($1, $2, $3, 'owner')",
        rid, hid, shopper_id)
    await admin_conn.execute(
        "INSERT INTO household_profiles (retailer_id, household_id, adults, allergens) VALUES ($1, $2, 2, $3)",
        rid, hid, allergens)


async def test_keyword_search_returns_price_stock_and_location(client, services, world) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    page = await _search(client, s.headers, w.branches[0], q="rice", limit=50)
    assert page["items"]
    for it in page["items"]:
        assert "rice" in it["name_en"].lower() or "rice" in " ".join(it.get("diet_tags", [])).lower() \
            or it["category_path"].startswith("grocery") or it["category_path"].startswith("baby")
        assert it["stock_status"] in ("in", "low", "out")
        assert it["price"] is not None and float(it["price"]) > 0
        assert it["available_qty"] is None  # shoppers never see raw quantities
        assert it["aisle"]


async def test_bangla_search(client, services, world) -> None:
    s = await login_shopper(client, services)
    page = await _search(client, s.headers, world["demo-mart"].branches[0], q="চাল")
    assert page["items"] and all("চাল" in (i["name_bn"] or "") for i in page["items"])


async def test_use_case_search_for_non_catalogue_words(client, services, world) -> None:
    s = await login_shopper(client, services)
    page = await _search(client, s.headers, world["demo-mart"].branches[0], q="leaking tap")
    names = [i["name_en"] for i in page["items"]]
    assert any("Tap Washer" in n for n in names) and any("Plumber Tape" in n for n in names)


async def test_filters_department_price_diet_and_pagination(client, services, world) -> None:
    s = await login_shopper(client, services)
    b = world["demo-mart"].branches[0]
    page = await _search(client, s.headers, b, department="electronics", max_price="500", limit=5)
    assert page["has_more"] and len(page["items"]) == 5
    assert all(i["department"] == "electronics" and float(i["price"]) <= 500 for i in page["items"])
    page2 = await _search(client, s.headers, b, department="electronics", max_price="500", limit=5, offset=5)
    assert {i["id"] for i in page["items"]}.isdisjoint({i["id"] for i in page2["items"]})
    vegan = await _search(client, s.headers, b, diet="vegan", q="milk")
    assert vegan["items"] and all("vegan" in i["diet_tags"] for i in vegan["items"])
    instock = await _search(client, s.headers, b, in_stock_only="true", limit=100)
    assert all(i["stock_status"] != "out" for i in instock["items"])


async def test_input_validation_and_injection_safety(client, services, world) -> None:
    s = await login_shopper(client, services)
    b = str(world["demo-mart"].branches[0])
    r = await client.get("/v1/catalogue/products", params={"branch_id": b, "limit": 1000}, headers=s.headers)
    assert r.status_code == 422
    r = await client.get("/v1/catalogue/products", params={"branch_id": b, "q": "x" * 201}, headers=s.headers)
    assert r.status_code == 422
    r = await client.get("/v1/catalogue/products", params={"branch_id": "not-a-uuid"}, headers=s.headers)
    assert r.status_code == 422
    page = await _search(client, s.headers, b, q="%")
    assert page["items"] == []  # wildcard is escaped, not a match-all
    page = await _search(client, s.headers, b, q="'; DROP TABLE products; --")
    assert page["items"] == []
    assert (await _search(client, s.headers, b, q="rice"))["items"]  # table still there


async def test_allergen_hard_filter(client, services, admin_conn, world) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    b = w.branches[0]
    before = await _search(client, s.headers, b, q="biscuits", limit=100)
    assert any("Peanut Butter Biscuits" in i["name_en"] for i in before["items"])
    await _set_allergies(admin_conn, w.id, s.shopper_id, ["peanut"])

    after = await _search(client, s.headers, b, department="grocery", limit=100, q="biscuits")
    assert not any("Peanut" in i["name_en"] for i in after["items"])
    # Scan the whole catalogue: nothing that contains OR may contain peanut is ever returned.
    offset, seen = 0, 0
    while True:
        page = await _search(client, s.headers, b, limit=100, offset=offset)
        for it in page["items"]:
            seen += 1
            assert "peanut" not in it["allergens"], it["name_en"]
            detail = (await client.get(f"/v1/catalogue/products/{it['id']}", params={"branch_id": str(b)},
                                       headers=s.headers)).json() if "Chocolate" in it["name_en"] else None
            assert detail is None or "peanut" not in detail["may_contain"]
        if not page["has_more"]:
            break
        offset += 100
    assert seen > 300
    # Chocolate "may contain peanut" is excluded; unverified-allergen brand is excluded in food departments.
    choc = await _search(client, s.headers, b, q="chocolate")
    assert choc["items"] == []
    mithai = await _search(client, s.headers, b, q="Mithai House")
    assert mithai["items"] == []


async def test_allergen_warning_on_product_page(client, services, admin_conn, world) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    await _set_allergies(admin_conn, w.id, s.shopper_id, ["milk", "gluten"])
    pid = await product_id(admin_conn, w.id, "Crunchy Co Peanut Butter Biscuits 150g")
    r = await client.get(f"/v1/catalogue/products/{pid}", params={"branch_id": str(w.branches[0])},
                         headers=s.headers)
    assert r.status_code == 200
    assert r.json()["allergen_warning"] == ["gluten", "milk"]


async def test_age_restricted_items(client, services, admin_conn, world) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    b = w.branches[0]
    assert (await _search(client, s.headers, b, q="energy drink"))["items"] == []
    pid = await product_id(admin_conn, w.id, "%Energy Drink%")
    r = await client.get(f"/v1/catalogue/products/{pid}", params={"branch_id": str(b)}, headers=s.headers)
    assert r.status_code == 404
    staff = await login_staff(client, "demo-mart", "manager")
    assert (await _search(client, staff, b, q="energy drink"))["items"]
    await admin_conn.execute("UPDATE shoppers SET age_verified_at = now() WHERE id = $1", s.shopper_id)
    assert (await _search(client, s.headers, b, q="energy drink"))["items"]


async def test_stock_status_and_other_branches(client, services, admin_conn, world) -> None:
    w = world["demo-mart"]
    pid = await product_id(admin_conn, w.id, "Nodi Moong Dal 1kg")
    b0, b1 = w.branches[0], w.branches[1]
    await admin_conn.execute(
        "UPDATE inventory SET qty_on_hand = 0, qty_reserved = 0, next_restock_at = current_date + 2 "
        "WHERE product_id = $1 AND branch_id = $2", pid, b0)
    await admin_conn.execute(
        "UPDATE inventory SET qty_on_hand = 3, qty_reserved = 0 WHERE product_id = $1 AND branch_id = $2", pid, b1)
    s = await login_shopper(client, services)
    d = (await client.get(f"/v1/catalogue/products/{pid}", params={"branch_id": str(b0)}, headers=s.headers)).json()
    assert d["stock_status"] == "out" and d["next_restock_at"]
    assert any(o["branch_id"] == str(b1) and o["stock_status"] == "low" for o in d["other_branches"])
    await admin_conn.execute(
        "UPDATE inventory SET qty_on_hand = 50, qty_reserved = 48 WHERE product_id = $1 AND branch_id = $2", pid, b0)
    d = (await client.get(f"/v1/catalogue/products/{pid}", params={"branch_id": str(b0)}, headers=s.headers)).json()
    assert d["stock_status"] == "low"  # reserved stock is not available
    staff = await login_staff(client, "demo-mart", "manager")
    d = (await client.get(f"/v1/catalogue/products/{pid}", params={"branch_id": str(b0)}, headers=staff)).json()
    assert float(d["available_qty"]) == 2


async def test_barcode_lookup_and_categories(client, services, admin_conn, world) -> None:
    w = world["demo-mart"]
    s = await login_shopper(client, services)
    code = await admin_conn.fetchval(
        "SELECT barcode FROM products WHERE retailer_id = $1 AND min_age IS NULL LIMIT 1", w.id)
    r = await client.get(f"/v1/catalogue/barcode/{code}", params={"branch_id": str(w.branches[0])},
                         headers=s.headers)
    assert r.status_code == 200
    cats = (await client.get("/v1/catalogue/categories", headers=s.headers)).json()
    assert {"grocery", "household", "personal_care", "electronics"} <= {c["department"] for c in cats}
