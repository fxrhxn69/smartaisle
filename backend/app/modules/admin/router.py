"""Retailer administration: staff & roles, customers (masked PII), audited unmasking, audit log."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict, Field

from app.core.audit import audit_principal
from app.core.deps import Services, get_services, require_staff, tenant_db
from app.core.errors import AppError, not_found
from app.core.phone import mask_phone
from app.core.security import Principal, hash_password
from app.modules.auth.service import revoke_all_for_subject

router = APIRouter(prefix="/v1/admin", tags=["admin"])

Role = Literal["retailer_admin", "manager", "staff"]


# ------------------------------------------------------------------ staff
class StaffCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    full_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=12, max_length=256)
    role: Role
    branch_ids: list[UUID] = Field(default_factory=list, max_length=200)


class StaffPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Role | None = None
    status: Literal["active", "suspended"] | None = None
    branch_ids: list[UUID] | None = Field(default=None, max_length=200)


class StaffOut(BaseModel):
    id: UUID
    email: str
    full_name: str
    role: str
    branch_ids: list[UUID]
    status: str
    last_login_at: datetime | None


async def _validate_branches(conn: asyncpg.Connection, rid: UUID, ids: list[UUID]) -> None:
    if not ids:
        return
    n = await conn.fetchval(
        "SELECT count(*) FROM branches WHERE retailer_id = $1 AND id = ANY($2::uuid[])", rid, ids
    )
    if n != len(set(ids)):
        raise AppError(422, "invalid_branch", "one or more branches do not exist")


@router.get("/staff", response_model=list[StaffOut])
async def list_staff(
    p: Principal = Depends(require_staff("manager")), conn: asyncpg.Connection = Depends(tenant_db)
) -> list[StaffOut]:
    rows = await conn.fetch(
        "SELECT id, email, full_name, role::text AS role, branch_ids, status::text AS status, last_login_at FROM staff_users WHERE retailer_id = $1 AND status <> 'deleted' ORDER BY email",
        p.retailer_id,
    )
    return [StaffOut(**dict(r)) for r in rows]


@router.post("/staff", response_model=StaffOut, status_code=status.HTTP_201_CREATED)
async def create_staff(
    body: StaffCreate,
    p: Principal = Depends(require_staff("retailer_admin")),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> StaffOut:
    await _validate_branches(conn, p.retailer_id, body.branch_ids)
    try:
        row = await conn.fetchrow(
            """INSERT INTO staff_users (id, retailer_id, email, full_name, password_hash, role, branch_ids)
                VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id, email, full_name, role::text AS role, branch_ids, status::text AS status, last_login_at""",
            uuid.uuid4(), p.retailer_id, body.email.lower(), body.full_name, hash_password(body.password),
            body.role, body.branch_ids,
        )
    except asyncpg.UniqueViolationError as exc:
        raise AppError(409, "conflict", "a staff user with this email exists") from exc
    assert row is not None
    await audit_principal(conn, p, "staff.create", entity_type="staff_user", entity_id=row["id"],
                          metadata={"role": body.role})
    return StaffOut(**dict(row))


@router.patch("/staff/{staff_id}", response_model=StaffOut)
async def patch_staff(
    staff_id: UUID,
    body: StaffPatch,
    p: Principal = Depends(require_staff("retailer_admin")),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> StaffOut:
    if staff_id == p.sub and (body.role not in (None, "retailer_admin") or body.status == "suspended"):
        raise AppError(422, "self_lockout", "you cannot demote or suspend yourself")
    if body.branch_ids is not None:
        await _validate_branches(conn, p.retailer_id, body.branch_ids)
    row = await conn.fetchrow(
        """UPDATE staff_users SET role = coalesce($3, role), status = coalesce($4, status),
                                   branch_ids = coalesce($5, branch_ids)
            WHERE retailer_id = $1 AND id = $2 AND status <> 'deleted' RETURNING id, email, full_name, role::text AS role, branch_ids, status::text AS status, last_login_at""",
        p.retailer_id, staff_id, body.role, body.status, body.branch_ids,
    )
    if row is None:
        raise not_found("staff user")
    if body.role is not None or body.status == "suspended" or body.branch_ids is not None:
        # Privilege change: force re-login so new tokens carry the new claims.
        await revoke_all_for_subject(conn, p.retailer_id, staff_id)
    await audit_principal(conn, p, "staff.update", entity_type="staff_user", entity_id=staff_id,
                          metadata=body.model_dump(mode="json", exclude_none=True))
    return StaffOut(**dict(row))


# ------------------------------------------------------------------ customers
class CustomerOut(BaseModel):
    id: UUID
    phone_masked: str
    status: str
    preferred_locale: str
    created_at: datetime


class CustomerPage(BaseModel):
    items: list[CustomerOut]
    limit: int
    offset: int
    has_more: bool


class UnmaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=10, max_length=500)


class UnmaskOut(BaseModel):
    id: UUID
    phone: str


@router.get("/customers", response_model=CustomerPage)
async def list_customers(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    p: Principal = Depends(require_staff("manager")),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> CustomerPage:
    rows = await conn.fetch(
        """SELECT id, phone_last4, status::text AS status, preferred_locale, created_at FROM shoppers
           WHERE retailer_id = $1 AND status <> 'deleted' ORDER BY created_at DESC LIMIT $2 OFFSET $3""",
        p.retailer_id, limit + 1, offset,
    )
    items = [
        CustomerOut(id=r["id"], phone_masked=mask_phone(r["phone_last4"]), status=r["status"],
                    preferred_locale=r["preferred_locale"], created_at=r["created_at"])
        for r in rows[:limit]
    ]
    return CustomerPage(items=items, limit=limit, offset=offset, has_more=len(rows) > limit)


@router.post("/customers/{shopper_id}/unmask", response_model=UnmaskOut)
async def unmask_customer(
    shopper_id: UUID,
    body: UnmaskIn,
    p: Principal = Depends(require_staff("retailer_admin")),
    conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> UnmaskOut:
    row = await conn.fetchrow(
        "SELECT phone_enc FROM shoppers WHERE retailer_id = $1 AND id = $2 AND status <> 'deleted'",
        p.retailer_id, shopper_id,
    )
    if row is None:
        raise not_found("customer")
    phone = svc.cipher.decrypt(row["phone_enc"], retailer_id=p.retailer_id, purpose="shopper.phone")
    # Audit row is written in the same transaction: no audit, no unmask.
    await audit_principal(conn, p, "pii.unmask", entity_type="shopper", entity_id=shopper_id, reason=body.reason)
    return UnmaskOut(id=shopper_id, phone=phone)


# ------------------------------------------------------------------ audit log
class AuditOut(BaseModel):
    id: int
    actor_type: str
    actor_id: UUID | None
    action: str
    entity_type: str | None
    entity_id: UUID | None
    reason: str | None
    metadata: dict[str, Any]
    created_at: datetime


@router.get("/audit-logs", response_model=list[AuditOut])
async def audit_logs(
    action: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=100, ge=1, le=500),
    p: Principal = Depends(require_staff("retailer_admin")),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> list[AuditOut]:
    rows = await conn.fetch(
        """SELECT id, actor_type, actor_id, action, entity_type, entity_id, reason, metadata, created_at
           FROM audit_logs WHERE retailer_id = $1 AND ($2::text IS NULL OR action = $2)
           ORDER BY id DESC LIMIT $3""",
        p.retailer_id, action, limit,
    )
    return [AuditOut(**dict(r)) for r in rows]
