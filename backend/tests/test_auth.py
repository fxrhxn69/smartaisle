"""OTP login, rate limiting, brute-force protection, device binding, token rotation, staff login."""

from __future__ import annotations

from app.core.security import Principal, issue_access_token
from tests.conftest import login_shopper, new_device, new_phone, request_code

SLUG = {"X-Retailer-Slug": "demo-mart"}


async def test_otp_login_creates_shopper_with_encrypted_phone(client, services, admin_conn) -> None:
    s = await login_shopper(client, services)
    row = await admin_conn.fetchrow("SELECT phone_enc, phone_hash, phone_last4 FROM shoppers WHERE id = $1",
                                    s.shopper_id)
    assert s.phone[1:].encode() not in bytes(row["phone_enc"])
    assert row["phone_last4"] == s.phone[-4:]
    otp = await admin_conn.fetchrow("SELECT code_hash FROM otp_challenges ORDER BY created_at DESC LIMIT 1")
    assert len(bytes(otp["code_hash"])) == 32  # stored hashed only
    r = await client.get("/v1/me", headers=s.headers)
    assert r.status_code == 200 and r.json()["phone"] == s.phone


async def test_second_login_is_existing_account(client, services) -> None:
    phone, device = new_phone(), new_device()
    first = await login_shopper(client, services, phone=phone, device=device)
    await services.redis.flushall()
    code = await request_code(client, services.sms, "demo-mart", phone, device)
    r = await client.post("/v1/auth/otp/verify", json={"phone": phone, "code": code, "device_id": device},
                          headers=SLUG)
    assert r.json()["is_new"] is False and r.json()["shopper_id"] == str(first.shopper_id)


async def test_otp_request_validation(client) -> None:
    r = await client.post("/v1/auth/otp/request", json={"phone": new_phone(), "device_id": new_device()})
    assert r.status_code == 422  # missing tenant header
    r = await client.post("/v1/auth/otp/request", json={"phone": new_phone(), "device_id": new_device()},
                          headers={"X-Retailer-Slug": "no-such-shop"})
    assert r.status_code == 404
    r = await client.post("/v1/auth/otp/request", json={"phone": "12345678", "device_id": new_device()},
                          headers=SLUG)
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_phone"
    r = await client.post("/v1/auth/otp/request", json={"phone": new_phone(), "device_id": "short"}, headers=SLUG)
    assert r.status_code == 422
    r = await client.post("/v1/auth/otp/request",
                          json={"phone": new_phone(), "device_id": new_device(), "extra": 1}, headers=SLUG)
    assert r.status_code == 422


async def test_otp_resend_is_throttled(client, services) -> None:
    phone, device = new_phone(), new_device()
    await request_code(client, services.sms, "demo-mart", phone, device)
    r = await client.post("/v1/auth/otp/request", json={"phone": phone, "device_id": device}, headers=SLUG)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0


async def test_otp_per_ip_limit(client, services, settings) -> None:
    for _ in range(settings.otp_per_ip_per_hour):
        r = await client.post("/v1/auth/otp/request", json={"phone": new_phone(), "device_id": new_device()},
                              headers=SLUG)
        assert r.status_code == 202
    r = await client.post("/v1/auth/otp/request", json={"phone": new_phone(), "device_id": new_device()},
                          headers=SLUG)
    assert r.status_code == 429


async def test_otp_brute_force_lockout(client, services, settings) -> None:
    phone, device = new_phone(), new_device()
    code = await request_code(client, services.sms, "demo-mart", phone, device)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(settings.otp_max_attempts):
        r = await client.post("/v1/auth/otp/verify", json={"phone": phone, "code": wrong, "device_id": device},
                              headers=SLUG)
        assert r.status_code == 400
    # Locked: even the correct code is refused now.
    r = await client.post("/v1/auth/otp/verify", json={"phone": phone, "code": code, "device_id": device},
                          headers=SLUG)
    assert r.status_code == 429


async def test_otp_attempt_cap_persists_in_db_without_redis(client, services, settings) -> None:
    phone, device = new_phone(), new_device()
    code = await request_code(client, services.sms, "demo-mart", phone, device)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(settings.otp_max_attempts):
        await client.post("/v1/auth/otp/verify", json={"phone": phone, "code": wrong, "device_id": device},
                          headers=SLUG)
    await services.redis.flushall()  # attacker evades the Redis lock somehow
    r = await client.post("/v1/auth/otp/verify", json={"phone": phone, "code": code, "device_id": device},
                          headers=SLUG)
    assert r.status_code == 400  # challenge is burnt in the DB


async def test_otp_must_be_verified_from_requesting_device(client, services) -> None:
    phone, device = new_phone(), new_device()
    code = await request_code(client, services.sms, "demo-mart", phone, device)
    r = await client.post("/v1/auth/otp/verify",
                          json={"phone": phone, "code": code, "device_id": new_device()}, headers=SLUG)
    assert r.status_code == 400


async def test_otp_single_use(client, services) -> None:
    phone, device = new_phone(), new_device()
    code = await request_code(client, services.sms, "demo-mart", phone, device)
    body = {"phone": phone, "code": code, "device_id": device}
    assert (await client.post("/v1/auth/otp/verify", json=body, headers=SLUG)).status_code == 200
    assert (await client.post("/v1/auth/otp/verify", json=body, headers=SLUG)).status_code == 400


async def test_older_code_invalid_after_new_request(client, services) -> None:
    phone, device = new_phone(), new_device()
    old = await request_code(client, services.sms, "demo-mart", phone, device)
    await services.redis.flushall()
    new = await request_code(client, services.sms, "demo-mart", phone, device)
    if old == new:
        return  # 1-in-a-million collision
    r = await client.post("/v1/auth/otp/verify", json={"phone": phone, "code": old, "device_id": device},
                          headers=SLUG)
    assert r.status_code == 400


async def test_access_token_bound_to_device(client, services) -> None:
    s = await login_shopper(client, services)
    r = await client.get("/v1/me", headers={"Authorization": f"Bearer {s.access}", "X-Device-Id": new_device()})
    assert r.status_code == 401
    r = await client.get("/v1/me", headers={"Authorization": f"Bearer {s.access}"})
    assert r.status_code == 401


async def test_refresh_rotation_and_reuse_detection(client, services) -> None:
    s = await login_shopper(client, services)
    r1 = await client.post("/v1/auth/refresh", json={"refresh_token": s.refresh, "device_id": s.device})
    assert r1.status_code == 200
    new_refresh = r1.json()["refresh_token"]
    assert new_refresh != s.refresh
    # Reusing the old (rotated) token is detected: the whole family is revoked ...
    r2 = await client.post("/v1/auth/refresh", json={"refresh_token": s.refresh, "device_id": s.device})
    assert r2.status_code == 401
    # ... including the legitimately rotated token.
    r3 = await client.post("/v1/auth/refresh", json={"refresh_token": new_refresh, "device_id": s.device})
    assert r3.status_code == 401


async def test_refresh_requires_bound_device(client, services) -> None:
    s = await login_shopper(client, services)
    r = await client.post("/v1/auth/refresh", json={"refresh_token": s.refresh, "device_id": new_device()})
    assert r.status_code == 401
    r = await client.post("/v1/auth/refresh", json={"refresh_token": s.refresh, "device_id": s.device})
    assert r.status_code == 401  # family revoked after the mismatch


async def test_refresh_garbage_tokens(client) -> None:
    for tok in ["x" * 50, "not-a-uuid." + "a" * 40, "00000000-0000-0000-0000-000000000000." + "a" * 43]:
        r = await client.post("/v1/auth/refresh", json={"refresh_token": tok})
        assert r.status_code == 401


async def test_logout_revokes_refresh(client, services) -> None:
    s = await login_shopper(client, services)
    r = await client.post("/v1/auth/logout", json={"refresh_token": s.refresh}, headers=s.headers)
    assert r.status_code == 204
    r = await client.post("/v1/auth/refresh", json={"refresh_token": s.refresh, "device_id": s.device})
    assert r.status_code == 401


async def test_revoked_device_cannot_refresh(client, services) -> None:
    s = await login_shopper(client, services)
    devices = (await client.get("/v1/me/devices", headers=s.headers)).json()
    r = await client.delete(f"/v1/me/devices/{devices[0]['id']}", headers=s.headers)
    assert r.status_code == 204
    r = await client.post("/v1/auth/refresh", json={"refresh_token": s.refresh, "device_id": s.device})
    assert r.status_code == 401


async def test_expired_access_token_rejected(client, services, settings, world) -> None:
    s = await login_shopper(client, services)
    rid = world["demo-mart"].id
    short = settings.model_copy(update={"access_ttl_s": -60})
    p = Principal(sub=s.shopper_id, retailer_id=rid, typ="shopper", device=services.hasher.device(rid, s.device).hex())
    r = await client.get("/v1/me", headers={"Authorization": f"Bearer {issue_access_token(short, p)}",
                                             "X-Device-Id": s.device})
    assert r.status_code == 401
    r = await client.get("/v1/me", headers={"Authorization": f"Bearer {issue_access_token(settings, p)}",
                                             "X-Device-Id": s.device})
    assert r.status_code == 200


# ------------------------------------------------------------------ staff
async def test_staff_login_and_lockout(client, admin_conn, settings) -> None:
    ok = await client.post("/v1/auth/staff/login", json={
        "retailer_slug": "city-grocer", "email": "MANAGER@city-grocer.example", "password": "SmartAisle-dev-2026!"})
    assert ok.status_code == 200 and ok.json()["role"] == "manager"
    bad = {"retailer_slug": "city-grocer", "email": "staff@city-grocer.example", "password": "wrong-password"}
    for _ in range(settings.staff_max_failed_logins):
        r = await client.post("/v1/auth/staff/login", json=bad)
        assert r.status_code == 401
    good = {**bad, "password": "SmartAisle-dev-2026!"}
    r = await client.post("/v1/auth/staff/login", json=good)
    assert r.status_code == 423
    n = await admin_conn.fetchval(
        "SELECT count(*) FROM audit_logs WHERE action = 'auth.staff_login_failed'")
    assert n >= settings.staff_max_failed_logins
    await admin_conn.execute(
        "UPDATE staff_users SET locked_until = NULL, failed_logins = 0 WHERE email = 'staff@city-grocer.example'")


async def test_staff_unknown_email_same_error(client) -> None:
    r = await client.post("/v1/auth/staff/login", json={
        "retailer_slug": "demo-mart", "email": "nobody@demo-mart.example", "password": "whatever-123"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_credentials"


async def test_staff_totp_enforced_when_enrolled(client, admin_conn, services, world) -> None:
    from app.core.security import hash_password, totp_now
    rid = world["demo-mart"].id
    secret = "JBSWY3DPEHPK3PXP"
    enc = services.cipher.encrypt(secret, retailer_id=rid, purpose="staff.totp")
    await admin_conn.execute(
        """INSERT INTO staff_users (retailer_id, email, full_name, password_hash, role, totp_secret_enc)
           VALUES ($1, 'mfa@demo-mart.example', 'MFA Admin', $2, 'retailer_admin', $3)""",
        rid, hash_password("Mfa-admin-password-1"), enc,
    )
    body = {"retailer_slug": "demo-mart", "email": "mfa@demo-mart.example", "password": "Mfa-admin-password-1"}
    assert (await client.post("/v1/auth/staff/login", json=body)).status_code == 401
    assert (await client.post("/v1/auth/staff/login", json={**body, "totp_code": totp_now(secret)})).status_code == 200
