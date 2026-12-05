"""Shopper self-service: profile, consents (personalization and marketing are separate), devices,
data export and account deletion."""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from app.core.audit import audit_principal
from app.core.deps import Services, get_services, require_shopper, tenant_db
from app.core.errors import not_found
from app.core.security import Principal
from app.modules.auth.service import revoke_all_for_subject

router = APIRouter(prefix="/v1/me", tags=["me"])

POLICY_VERSION = "2026-12"


class MeOut(BaseModel):
    id: UUID
    phone: str
    name: str | None
    preferred_locale: str
    age_verified: bool
    consents: dict[str, bool]
    created_at: datetime


class MePatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(default=None, max_length=80)
    preferred_locale: Literal["bn", "en"] | None = None


class ConsentsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    personalization: bool | None = None
    marketing: bool | None = None
    policy_version: str = Field(default=POLICY_VERSION, max_length=32)


class DeviceOut(BaseModel):
    id: UUID
    platform: str
    bound_at: datetime
    last_seen_at: datetime | None
    revoked: bool


async def _consents(conn: asyncpg.Connection, rid: UUID, sid: UUID) -> dict[str, bool]:
    rows = await conn.fetch(
        """SELECT DISTINCT ON (consent) consent::text AS consent, granted FROM consents
           WHERE retailer_id = $1 AND shopper_id = $2 ORDER BY consent, created_at DESC, id""",
        rid, sid,
    )
    out = {"personalization": False, "marketing": False}  # default: opted out
    out.update({r["consent"]: r["granted"] for r in rows})
    return out


async def _load_me(conn: asyncpg.Connection, svc: Services, p: Principal) -> MeOut:
    r = await conn.fetchrow(
        """SELECT id, phone_enc, name_enc, preferred_locale, age_verified_at, created_at FROM shoppers
           WHERE retailer_id = $1 AND id = $2 AND status = 'active'""",
        p.retailer_id, p.sub,
    )
    if r is None:
        raise not_found("account")
    dec = svc.cipher.decrypt
    return MeOut(
        id=r["id"],
        phone=dec(r["phone_enc"], retailer_id=p.retailer_id, purpose="shopper.phone"),
        name=dec(r["name_enc"], retailer_id=p.retailer_id, purpose="shopper.name") if r["name_enc"] else None,
        preferred_locale=r["preferred_locale"],
        age_verified=r["age_verified_at"] is not None,
        consents=await _consents(conn, p.retailer_id, p.sub),
        created_at=r["created_at"],
    )


@router.get("", response_model=MeOut)
async def get_me(
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> MeOut:
    return await _load_me(conn, svc, p)


@router.patch("", response_model=MeOut)
async def patch_me(
    body: MePatch, p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> MeOut:
    fields = body.model_dump(exclude_unset=True)
    name_enc = (svc.cipher.encrypt(body.name, retailer_id=p.retailer_id, purpose="shopper.name")
                if body.name else None)
    await conn.execute(
        """UPDATE shoppers SET
             name_enc = CASE WHEN $3 THEN $4 ELSE name_enc END,
             preferred_locale = coalesce($5, preferred_locale)
           WHERE retailer_id = $1 AND id = $2""",
        p.retailer_id, p.sub, "name" in fields, name_enc, body.preferred_locale,
    )
    return await _load_me(conn, svc, p)


@router.get("/consents", response_model=dict[str, bool])
async def get_consents(
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db)
) -> dict[str, bool]:
    return await _consents(conn, p.retailer_id, p.sub)


@router.put("/consents", response_model=dict[str, bool])
async def put_consents(
    body: ConsentsIn, request: Request,
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, bool]:
    current = await _consents(conn, p.retailer_id, p.sub)
    source = "kiosk" if request.headers.get("X-Channel") == "kiosk" else "app"
    for kind in ("personalization", "marketing"):
        val = getattr(body, kind)
        if val is not None and val != current[kind]:
            await conn.execute(
                """INSERT INTO consents (retailer_id, shopper_id, consent, granted, policy_version, source)
                   VALUES ($1, $2, $3, $4, $5, $6)""",
                p.retailer_id, p.sub, kind, val, body.policy_version, source,
            )
            await audit_principal(conn, p, f"consent.{kind}.{'grant' if val else 'revoke'}",
                                  entity_type="shopper", entity_id=p.sub)
    return await _consents(conn, p.retailer_id, p.sub)


@router.get("/devices", response_model=list[DeviceOut])
async def devices(
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db)
) -> list[DeviceOut]:
    rows = await conn.fetch(
        """SELECT id, platform, bound_at, last_seen_at, revoked_at IS NOT NULL AS revoked
           FROM shopper_devices WHERE retailer_id = $1 AND shopper_id = $2 ORDER BY bound_at DESC""",
        p.retailer_id, p.sub,
    )
    return [DeviceOut(**dict(r)) for r in rows]


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_device(
    device_id: UUID, p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db)
) -> Response:
    dh = await conn.fetchval(
        """UPDATE shopper_devices SET revoked_at = now()
           WHERE retailer_id = $1 AND shopper_id = $2 AND id = $3 RETURNING device_id_hash""",
        p.retailer_id, p.sub, device_id,
    )
    if dh is None:
        raise not_found("device")
    await conn.execute(
        """UPDATE refresh_tokens SET revoked_at = coalesce(revoked_at, now())
           WHERE retailer_id = $1 AND subject_id = $2 AND device_id_hash = $3""",
        p.retailer_id, p.sub, dh,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/data-export")
async def data_export(
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> dict[str, Any]:
    """Synchronous JSON export for MVP (async job + expiring download link in a later phase)."""
    me = await _load_me(conn, svc, p)
    rid, sid = p.retailer_id, p.sub

    async def rows(sql: str) -> list[dict[str, Any]]:
        return [dict(r) for r in await conn.fetch(sql, rid, sid)]

    export: dict[str, Any] = {
        "profile": me.model_dump(mode="json"),
        "consent_history": await rows(
            """SELECT consent::text, granted, policy_version, source::text, created_at FROM consents
               WHERE retailer_id = $1 AND shopper_id = $2 ORDER BY created_at"""),
        "devices": await rows(
            """SELECT platform, bound_at, last_seen_at, revoked_at FROM shopper_devices
               WHERE retailer_id = $1 AND shopper_id = $2"""),
        "households": await rows(
            """SELECT h.id, h.name, m.role::text, hp.adults, hp.children, hp.allergens, hp.diet_tags
               FROM household_members m JOIN households h ON h.retailer_id = m.retailer_id AND h.id = m.household_id
               LEFT JOIN household_profiles hp ON hp.retailer_id = h.retailer_id AND hp.household_id = h.id
               WHERE m.retailer_id = $1 AND m.shopper_id = $2"""),
        "lists": await rows(
            """SELECT l.id, l.name, l.status::text, l.created_at,
                      coalesce(json_agg(json_build_object('product_id', i.product_id, 'qty', i.qty))
                               FILTER (WHERE i.id IS NOT NULL), '[]') AS items
               FROM shopping_lists l LEFT JOIN shopping_list_items i
                 ON i.retailer_id = l.retailer_id AND i.list_id = l.id
               WHERE l.retailer_id = $1 AND l.owner_shopper_id = $2 GROUP BY l.id"""),
        "orders": await rows(
            """SELECT id, order_no, status::text, total, created_at FROM orders
               WHERE retailer_id = $1 AND shopper_id = $2 ORDER BY created_at"""),
        "assistant_sessions": await rows(
            """SELECT s.id, s.channel::text, s.locale, s.created_at, s.requirement,
                      coalesce((SELECT json_agg(m.content ORDER BY m.id) FROM ai_messages m
                                WHERE m.retailer_id = s.retailer_id AND m.session_id = s.id AND m.role = 'event'),
                               '[]') AS conversation
               FROM ai_sessions s WHERE s.retailer_id = $1 AND s.shopper_id = $2 ORDER BY s.created_at"""),
    }
    await audit_principal(conn, p, "privacy.export", entity_type="shopper", entity_id=sid)
    return export


@router.delete("", status_code=status.HTTP_202_ACCEPTED)
async def delete_me(
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> dict[str, str]:
    """Anonymise immediately: PII is overwritten, sessions revoked, household links removed.
    Order rows remain (financial records) but are no longer linkable to a phone number."""
    rid, sid = p.retailer_id, p.sub
    tomb = secrets.token_hex(16)
    await conn.execute(
        """UPDATE shoppers SET status = 'deleted', deleted_at = now(), phone_hash = $3, phone_enc = $4,
                               phone_last4 = '0000', name_enc = NULL, accessibility = '{}'
           WHERE retailer_id = $1 AND id = $2""",
        rid, sid, svc.hasher.digest("deleted", tomb),
        svc.cipher.encrypt("", retailer_id=rid, purpose="shopper.phone"),
    )
    await conn.execute(
        "UPDATE shopper_devices SET revoked_at = now(), push_token_enc = NULL WHERE retailer_id = $1 AND shopper_id = $2",
        rid, sid,
    )
    await conn.execute("DELETE FROM household_members WHERE retailer_id = $1 AND shopper_id = $2", rid, sid)
    # Assistant: transcripts are erased; the PII-redacted tool-call audit stays, unlinked from the person.
    await conn.execute(
        """DELETE FROM ai_messages m USING ai_sessions s
           WHERE m.retailer_id = $1 AND s.retailer_id = $1 AND m.session_id = s.id AND s.shopper_id = $2""",
        rid, sid,
    )
    await conn.execute(
        """UPDATE ai_sessions SET shopper_id = NULL, household_id = NULL, pending_enc = NULL, constraints = '{}',
                                  requirement = NULL, last_proposal = NULL, status = 'abandoned'
           WHERE retailer_id = $1 AND shopper_id = $2""",
        rid, sid,
    )
    await conn.execute("UPDATE recommendation_events SET shopper_id = NULL WHERE retailer_id = $1 AND shopper_id = $2",
                       rid, sid)
    await revoke_all_for_subject(conn, rid, sid)
    await conn.execute(
        "INSERT INTO data_subject_requests (retailer_id, shopper_id, type, status, completed_at) "
        "VALUES ($1, $2, 'delete', 'completed', now())",
        rid, sid,
    )
    await audit_principal(conn, p, "privacy.delete", entity_type="shopper", entity_id=sid)
    return {"status": "deleted"}
