"""Consent, data export, account deletion, and seed-data coverage."""

from __future__ import annotations

from tests.conftest import Db, login_shopper


async def test_consents_are_separate_and_default_off(client, services, admin_conn) -> None:
    s = await login_shopper(client, services)
    assert (await client.get("/v1/me/consents", headers=s.headers)).json() == \
        {"personalization": False, "marketing": False}
    r = await client.put("/v1/me/consents", json={"personalization": True}, headers=s.headers)
    assert r.json() == {"personalization": True, "marketing": False}
    r = await client.put("/v1/me/consents", json={"personalization": True, "marketing": True}, headers=s.headers)
    assert r.json() == {"personalization": True, "marketing": True}
    r = await client.put("/v1/me/consents", json={"marketing": False}, headers=s.headers)
    assert r.json() == {"personalization": True, "marketing": False}
    hist = await admin_conn.fetch(
        "SELECT consent::text, granted FROM consents WHERE shopper_id = $1 ORDER BY created_at, id", s.shopper_id)
    assert [(h["consent"], h["granted"]) for h in hist] == [
        ("personalization", True), ("marketing", True), ("marketing", False)]


async def test_profile_update_encrypts_name(client, services, admin_conn) -> None:
    s = await login_shopper(client, services)
    r = await client.patch("/v1/me", json={"name": "Rahima Khatun", "preferred_locale": "en"}, headers=s.headers)
    assert r.status_code == 200 and r.json()["name"] == "Rahima Khatun"
    raw = await admin_conn.fetchval("SELECT name_enc FROM shoppers WHERE id = $1", s.shopper_id)
    assert b"Rahima" not in bytes(raw)


async def test_data_export_contains_only_own_data(client, services) -> None:
    s = await login_shopper(client, services)
    other = await login_shopper(client, services)
    await client.put("/v1/me/consents", json={"marketing": True}, headers=s.headers)
    r = await client.post("/v1/me/data-export", headers=s.headers)
    assert r.status_code == 200
    data = r.json()
    assert data["profile"]["phone"] == s.phone
    assert data["consent_history"][0]["granted"] is True
    assert len(data["devices"]) == 1
    assert other.phone not in r.text


async def test_account_deletion_anonymises_and_revokes(client, services, admin_conn) -> None:
    s = await login_shopper(client, services)
    r = await client.delete("/v1/me", headers=s.headers)
    assert r.status_code == 202
    row = await admin_conn.fetchrow("SELECT status, phone_last4, name_enc FROM shoppers WHERE id = $1",
                                    s.shopper_id)
    assert row["status"] == "deleted" and row["phone_last4"] == "0000" and row["name_enc"] is None
    assert (await client.get("/v1/me", headers=s.headers)).status_code == 404
    r = await client.post("/v1/auth/refresh", json={"refresh_token": s.refresh, "device_id": s.device})
    assert r.status_code == 401
    await services.redis.flushall()
    again = await login_shopper(client, services, phone=s.phone)
    assert again.shopper_id != s.shopper_id  # old identity is not re-linkable


async def test_seed_meets_spec(db: Db, admin_conn) -> None:
    for slug, info in db.seed.items():
        assert info["products"] >= 300, slug
        assert {"grocery", "household", "personal_care", "electronics"} <= set(info["departments"])
    missing = await admin_conn.fetchval(
        """SELECT count(*) FROM products p CROSS JOIN branches b
           WHERE b.retailer_id = p.retailer_id
             AND (NOT EXISTS (SELECT 1 FROM inventory i WHERE i.product_id = p.id AND i.branch_id = b.id)
               OR NOT EXISTS (SELECT 1 FROM product_prices pp WHERE pp.product_id = p.id AND pp.branch_id = b.id))""")
    assert missing == 0
    statuses = await admin_conn.fetchrow(
        """SELECT count(*) FILTER (WHERE qty_on_hand = 0) AS out_,
                  count(*) FILTER (WHERE qty_on_hand BETWEEN 1 AND low_stock_at) AS low_
           FROM inventory""")
    assert statuses["out_"] > 0 and statuses["low_"] > 0
