"""Authentication service.

Shopper: phone OTP with per-phone/IP/device rate limits, attempt caps, lockouts and device binding.
Staff:   email + password (+ TOTP when enrolled) with account lockout.
Tokens:  15-min JWT access tokens; opaque single-use refresh tokens "<retailer_id>.<secret>" rotated
         on every use, with reuse detection that revokes the whole token family.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime
from uuid import UUID

import asyncpg

from app.core.audit import write_audit
from app.core.crypto import constant_time_equals, random_token
from app.core.db import tenant_tx
from app.core.deps import Services, Tenant
from app.core.errors import AppError, rate_limited, unauthorized
from app.core.phone import normalize_phone
from app.core.ratelimit import Limit
from app.core.security import Principal, issue_access_token, verify_password, verify_totp
from app.modules.auth.schemas import ShopperLoginOut, StaffLoginOut, TokenPair

INVALID_CODE = AppError(400, "invalid_code", "the code is invalid or has expired")
INVALID_LOGIN = AppError(401, "invalid_credentials", "invalid credentials")


def _now() -> datetime:
    return datetime.now(UTC)


# ----------------------------------------------------------------------------- OTP
async def request_otp(svc: Services, tenant: Tenant, phone_raw: str, device_id: str, ip: str) -> int:
    s = svc.settings
    phone = normalize_phone(phone_raw, s.default_phone_region)
    ph = svc.hasher.phone(tenant.id, phone)
    dh = svc.hasher.device(tenant.id, device_id)
    rid = tenant.id

    locked = await svc.limiter.locked_for(f"otp:{rid}:{ph.hex()}")
    if locked:
        raise rate_limited(locked)
    ok, retry = await svc.limiter.check_all([
        Limit(f"otp:resend:{rid}:{ph.hex()}", 1, s.otp_resend_interval_s),
        Limit(f"otp:phone:{rid}:{ph.hex()}", s.otp_per_phone_per_hour, 3600),
        Limit(f"otp:ip:{svc.hasher.ip(ip).hex()}", s.otp_per_ip_per_hour, 3600),
        Limit(f"otp:dev:{rid}:{dh.hex()}", s.otp_per_device_per_hour, 3600),
    ])
    if not ok:
        raise rate_limited(retry)

    code = "".join(secrets.choice("0123456789") for _ in range(s.otp_length))
    challenge_id = uuid.uuid4()
    async with tenant_tx(svc.pool, rid) as conn:
        # Invalidate older open challenges for this phone: only the newest code works.
        await conn.execute(
            """UPDATE otp_challenges SET consumed_at = now()
               WHERE retailer_id = $1 AND phone_hash = $2 AND consumed_at IS NULL""",
            rid, ph,
        )
        await conn.execute(
            """INSERT INTO otp_challenges (id, retailer_id, phone_hash, code_hash, device_id_hash, ip_hash,
                                           expires_at)
               VALUES ($1, $2, $3, $4, $5, $6, now() + make_interval(secs => $7))""",
            challenge_id, rid, ph, svc.hasher.otp(challenge_id, code), dh, svc.hasher.ip(ip),
            float(s.otp_ttl_s),
        )
    await svc.sms.send(phone, f"Your verification code is {code}. It expires in {s.otp_ttl_s // 60} minutes. "
                              "Never share this code.")
    return s.otp_ttl_s


async def verify_otp(
    svc: Services, tenant: Tenant, phone_raw: str, code: str, device_id: str, platform: str, ip: str
) -> ShopperLoginOut:
    s = svc.settings
    rid = tenant.id
    phone = normalize_phone(phone_raw, s.default_phone_region)
    ph = svc.hasher.phone(rid, phone)
    dh = svc.hasher.device(rid, device_id)
    lock_key = f"otp:{rid}:{ph.hex()}"

    locked = await svc.limiter.locked_for(lock_key)
    if locked:
        raise rate_limited(locked)

    # Attempt accounting is committed in its own transaction so failures persist.
    async with tenant_tx(svc.pool, rid) as conn:
        ch = await conn.fetchrow(
            """UPDATE otp_challenges SET attempts = attempts + 1
               WHERE id = (SELECT id FROM otp_challenges
                           WHERE retailer_id = $1 AND phone_hash = $2 AND device_id_hash = $3
                             AND consumed_at IS NULL AND expires_at > now()
                           ORDER BY created_at DESC LIMIT 1)
                 AND attempts < $4
               RETURNING id, code_hash, attempts""",
            rid, ph, dh, s.otp_max_attempts,
        )
    if ch is None or not constant_time_equals(bytes(ch["code_hash"]), svc.hasher.otp(ch["id"], code)):
        fails = await svc.limiter.incr_failures(lock_key, s.otp_lockout_s)
        if fails >= s.otp_max_attempts:
            await svc.limiter.lock(lock_key, s.otp_lockout_s)
            async with tenant_tx(svc.pool, rid) as conn:
                await write_audit(conn, retailer_id=rid, actor_type="system", actor_id=None,
                                  action="auth.otp_lockout", ip_hash=svc.hasher.ip(ip))
        raise INVALID_CODE

    await svc.limiter.clear_failures(lock_key)
    async with tenant_tx(svc.pool, rid) as conn:
        consumed = await conn.fetchval(
            "UPDATE otp_challenges SET consumed_at = now() WHERE id = $1 AND consumed_at IS NULL RETURNING id",
            ch["id"],
        )
        if consumed is None:  # raced with a concurrent verify
            raise INVALID_CODE
        shopper = await conn.fetchrow(
            "SELECT id, status FROM shoppers WHERE retailer_id = $1 AND phone_hash = $2", rid, ph
        )
        is_new = shopper is None
        if shopper is None:
            shopper_id = uuid.uuid4()
            await conn.execute(
                """INSERT INTO shoppers (id, retailer_id, phone_hash, phone_enc, phone_last4, preferred_locale)
                   VALUES ($1, $2, $3, $4, $5, $6)""",
                shopper_id, rid, ph, svc.cipher.encrypt(phone, retailer_id=rid, purpose="shopper.phone"),
                phone[-4:], tenant.default_locale,
            )
        else:
            if shopper["status"] != "active":
                raise AppError(403, "account_disabled", "this account is not active")
            shopper_id = shopper["id"]
        await conn.execute(
            """INSERT INTO shopper_devices (retailer_id, shopper_id, device_id_hash, platform, last_seen_at)
               VALUES ($1, $2, $3, $4, now())
               ON CONFLICT (retailer_id, shopper_id, device_id_hash)
               DO UPDATE SET revoked_at = NULL, last_seen_at = now(), platform = EXCLUDED.platform""",
            rid, shopper_id, dh, platform,
        )
        principal = Principal(sub=shopper_id, retailer_id=rid, typ="shopper", device=dh.hex())
        pair = await _issue_pair(conn, svc, principal, device_hash=dh, family_id=None)
        await write_audit(conn, retailer_id=rid, actor_type="shopper", actor_id=shopper_id,
                          action="auth.login", metadata={"new": is_new, "platform": platform},
                          ip_hash=svc.hasher.ip(ip))
    return ShopperLoginOut(**pair.model_dump(), shopper_id=shopper_id, is_new=is_new)


# ----------------------------------------------------------------------------- tokens
async def _issue_pair(
    conn: asyncpg.Connection, svc: Services, p: Principal, *, device_hash: bytes | None, family_id: UUID | None
) -> TokenPair:
    ttl = svc.settings.shopper_refresh_ttl_s if p.typ == "shopper" else svc.settings.staff_refresh_ttl_s
    raw = f"{p.retailer_id}.{random_token(32)}"
    token_id = uuid.uuid4()
    await conn.execute(
        """INSERT INTO refresh_tokens (id, retailer_id, subject_type, subject_id, family_id, token_hash,
                                       device_id_hash, expires_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7, now() + make_interval(secs => $8))""",
        token_id, p.retailer_id, p.typ, p.sub, family_id or uuid.uuid4(), svc.hasher.token(raw),
        device_hash, float(ttl),
    )
    return TokenPair(
        access_token=issue_access_token(svc.settings, p),
        refresh_token=raw,
        expires_in=svc.settings.access_ttl_s,
    )


def _split_refresh(raw: str) -> UUID:
    rid_s, sep, secret = raw.partition(".")
    if not sep or len(secret) < 30:
        raise unauthorized("invalid refresh token")
    try:
        return UUID(rid_s)
    except ValueError as exc:
        raise unauthorized("invalid refresh token") from exc


async def refresh(svc: Services, raw: str, device_id: str | None) -> TokenPair:
    rid = _split_refresh(raw)
    async with tenant_tx(svc.pool, rid) as conn:
        tok = await conn.fetchrow(
            """SELECT id, subject_type, subject_id, family_id, device_id_hash, expires_at, revoked_at
               FROM refresh_tokens WHERE retailer_id = $1 AND token_hash = $2 FOR UPDATE""",
            rid, svc.hasher.token(raw),
        )
        if tok is None:
            raise unauthorized("invalid refresh token")
        reuse = tok["revoked_at"] is not None
        bad_device = tok["subject_type"] == "shopper" and (
            device_id is None
            or not constant_time_equals(bytes(tok["device_id_hash"] or b""), svc.hasher.device(rid, device_id))
        )
        if reuse or bad_device:
            await _revoke_family(conn, rid, tok["family_id"])
            await write_audit(conn, retailer_id=rid, actor_type=tok["subject_type"], actor_id=tok["subject_id"],
                              action="auth.refresh_reuse" if reuse else "auth.refresh_device_mismatch")
        if tok["expires_at"] <= _now():
            await conn.execute("UPDATE refresh_tokens SET revoked_at = now() WHERE id = $1", tok["id"])
    # Commit revocations before raising.
    if tok is None or reuse or bad_device or tok["expires_at"] <= _now():
        raise unauthorized("invalid refresh token")

    async with tenant_tx(svc.pool, rid) as conn:
        principal = await _load_principal(conn, svc, rid, tok["subject_type"], tok["subject_id"],
                                          tok["device_id_hash"])
        if principal is None:
            await _revoke_family(conn, rid, tok["family_id"])
        else:
            # Single-use: mark old token revoked; concurrent use of the same token loses the race.
            updated = await conn.fetchval(
                "UPDATE refresh_tokens SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL RETURNING id",
                tok["id"],
            )
            if updated is None:
                principal = None
            else:
                pair = await _issue_pair(conn, svc, principal, device_hash=tok["device_id_hash"],
                                         family_id=tok["family_id"])
                await conn.execute(
                    """UPDATE refresh_tokens SET replaced_by =
                         (SELECT id FROM refresh_tokens WHERE retailer_id = $1 AND token_hash = $2)
                       WHERE id = $3""",
                    rid, svc.hasher.token(pair.refresh_token), tok["id"],
                )
                return pair
    raise unauthorized("invalid refresh token")


async def _load_principal(
    conn: asyncpg.Connection, svc: Services, rid: UUID, typ: str, sub: UUID, device_hash: bytes | None
) -> Principal | None:
    if typ == "shopper":
        ok = await conn.fetchval(
            """SELECT 1 FROM shoppers s JOIN shopper_devices d
                 ON d.retailer_id = s.retailer_id AND d.shopper_id = s.id
               WHERE s.retailer_id = $1 AND s.id = $2 AND s.status = 'active'
                 AND d.device_id_hash = $3 AND d.revoked_at IS NULL""",
            rid, sub, device_hash,
        )
        return Principal(sub=sub, retailer_id=rid, typ="shopper", device=bytes(device_hash or b"").hex()) if ok \
            else None
    if typ == "staff":
        row = await conn.fetchrow(
            "SELECT role, branch_ids FROM staff_users WHERE retailer_id = $1 AND id = $2 AND status = 'active'",
            rid, sub,
        )
        if row is None:
            return None
        return Principal(sub=sub, retailer_id=rid, typ="staff", role=row["role"],
                         branches=tuple(row["branch_ids"] or ()))
    return None


async def _revoke_family(conn: asyncpg.Connection, rid: UUID, family_id: UUID) -> None:
    await conn.execute(
        "UPDATE refresh_tokens SET revoked_at = coalesce(revoked_at, now()) WHERE retailer_id = $1 AND family_id = $2",
        rid, family_id,
    )


async def logout(svc: Services, p: Principal, raw: str) -> None:
    rid = _split_refresh(raw)
    if rid != p.retailer_id:
        return
    async with tenant_tx(svc.pool, rid) as conn:
        fam = await conn.fetchval(
            """SELECT family_id FROM refresh_tokens
               WHERE retailer_id = $1 AND token_hash = $2 AND subject_id = $3""",
            rid, svc.hasher.token(raw), p.sub,
        )
        if fam is not None:
            await _revoke_family(conn, rid, fam)
            await write_audit(conn, retailer_id=rid, actor_type=p.typ, actor_id=p.sub, action="auth.logout")


async def revoke_all_for_subject(conn: asyncpg.Connection, rid: UUID, subject_id: UUID) -> None:
    await conn.execute(
        """UPDATE refresh_tokens SET revoked_at = coalesce(revoked_at, now())
           WHERE retailer_id = $1 AND subject_id = $2""",
        rid, subject_id,
    )


# ----------------------------------------------------------------------------- staff
async def staff_login(
    svc: Services, tenant: Tenant, email: str, password: str, totp_code: str | None, ip: str
) -> StaffLoginOut:
    s = svc.settings
    rid = tenant.id
    email = email.lower()
    ok, retry = await svc.limiter.check_all([Limit(f"staff:ip:{svc.hasher.ip(ip).hex()}", 30, 900)])
    if not ok:
        raise rate_limited(retry)

    async with tenant_tx(svc.pool, rid) as conn:
        u = await conn.fetchrow(
            """SELECT id, password_hash, totp_secret_enc, role, branch_ids, status, failed_logins, locked_until
               FROM staff_users WHERE retailer_id = $1 AND email = $2 FOR UPDATE""",
            rid, email,
        )
        if u is not None and u["locked_until"] is not None and u["locked_until"] > _now():
            raise AppError(423, "account_locked", "account temporarily locked")
        pw_ok = verify_password(u["password_hash"] if u else None, password)
        mfa_ok = True
        if u is not None and pw_ok and u["totp_secret_enc"] is not None:
            secret = svc.cipher.decrypt(u["totp_secret_enc"], retailer_id=rid, purpose="staff.totp")
            mfa_ok = totp_code is not None and verify_totp(secret, totp_code)
        if u is None or not pw_ok or not mfa_ok or u["status"] != "active":
            if u is not None:
                fails = u["failed_logins"] + 1
                lock = fails >= s.staff_max_failed_logins
                await conn.execute(
                    """UPDATE staff_users SET failed_logins = $2,
                         locked_until = CASE WHEN $3 THEN now() + make_interval(secs => $4) END
                       WHERE id = $1""",
                    u["id"], 0 if lock else fails, lock, float(s.staff_lockout_s),
                )
                await write_audit(conn, retailer_id=rid, actor_type="staff", actor_id=u["id"],
                                  action="auth.staff_login_failed",
                                  metadata={"locked": lock, "mfa": not mfa_ok}, ip_hash=svc.hasher.ip(ip))
            failed = True
        else:
            failed = False
            await conn.execute(
                "UPDATE staff_users SET failed_logins = 0, locked_until = NULL, last_login_at = now() WHERE id = $1",
                u["id"],
            )
            p = Principal(sub=u["id"], retailer_id=rid, typ="staff", role=u["role"],
                          branches=tuple(u["branch_ids"] or ()))
            pair = await _issue_pair(conn, svc, p, device_hash=None, family_id=None)
            await write_audit(conn, retailer_id=rid, actor_type="staff", actor_id=u["id"],
                              action="auth.staff_login", ip_hash=svc.hasher.ip(ip))
    if failed:
        raise INVALID_LOGIN
    return StaffLoginOut(**pair.model_dump(), staff_id=u["id"], role=u["role"],
                         mfa_enrolled=u["totp_secret_enc"] is not None)

