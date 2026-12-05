from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel, Field

from app.ai.substitutes import get_substitutes
from app.core.audit import audit_principal
from app.core.deps import (
    Services,
    ensure_branch_access,
    get_services,
    require_shopper,
    require_staff,
    tenant_db,
)
from app.core.errors import AppError, not_found
from app.core.security import Principal
from app.modules.catalogue.service import ensure_branch
from app.modules.lists.router import shopper_context
from app.modules.lists.service import (
    bump,
    display_context,
    get_or_create_active_list,
    list_for_shopper,
    render_list,
    upsert_item,
)
from app.modules.orders.service import (
    Checkout,
    cancel_order,
    decide_substitution,
    list_orders,
    list_slots,
    order_branch,
    order_detail,
    order_shopper_context,
    propose_substitution,
)

router = APIRouter(tags=["orders"])
Locale = Query(default="en", pattern="^(en|bn)$")


@router.get("/v1/fulfilment/slots")
async def slots(
    branch_id: UUID, kind: Literal["pickup", "delivery"],
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    return {"slots": await list_slots(conn, p.retailer_id, branch_id, kind)}


class OrderIn(BaseModel):
    list_id: UUID
    fulfilment: Literal["pickup", "delivery"]
    slot_id: UUID
    payment_method: Literal["cash_on_delivery", "pay_at_counter"]
    sub_policy: Literal["ask_me", "no_substitutions"] = "ask_me"
    delivery_address: str | None = Field(default=None, max_length=300)


@router.post("/v1/orders", status_code=201)
async def place(
    body: OrderIn, response: Response, locale: str = Locale,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=64,
                                  pattern=r"^[A-Za-z0-9_\-]+$"),
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> dict[str, Any]:
    from app.modules.orders.service import place_order

    lst = await list_for_shopper(conn, p.retailer_id, p.sub, body.list_id, write=True)
    ctx = await shopper_context(conn, p, lst["branch_id"], locale)
    oid, created = await place_order(
        conn, ctx,
        Checkout(list_id=body.list_id, fulfilment=body.fulfilment, slot_id=body.slot_id,
                 payment_method=body.payment_method, sub_policy=body.sub_policy, address=body.delivery_address),
        idempotency_key=idempotency_key, cipher=svc.cipher, payments=svc.payments,
    )
    if created:
        await audit_principal(conn, p, "order.place", entity_type="order", entity_id=oid,
                              metadata={"fulfilment": body.fulfilment, "payment": body.payment_method})
    else:
        response.status_code = 200
    return await order_detail(conn, p.retailer_id, oid, shopper_id=p.sub, cipher=svc.cipher, locale=locale)


@router.get("/v1/orders")
async def my_orders(
    limit: int = Query(default=20, ge=1, le=100),
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    return {"orders": await list_orders(conn, p.retailer_id, p.sub, limit)}


@router.get("/v1/orders/{order_id}")
async def get_order(
    order_id: UUID, locale: str = Locale,
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> dict[str, Any]:
    return await order_detail(conn, p.retailer_id, order_id, shopper_id=p.sub, cipher=svc.cipher, locale=locale)


@router.post("/v1/orders/{order_id}/cancel")
async def cancel(
    order_id: UUID, p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> dict[str, Any]:
    await cancel_order(conn, p.retailer_id, order_id, p.sub)
    await audit_principal(conn, p, "order.cancel", entity_type="order", entity_id=order_id)
    return await order_detail(conn, p.retailer_id, order_id, shopper_id=p.sub, cipher=svc.cipher)


class DecisionIn(BaseModel):
    approve: bool


@router.post("/v1/orders/{order_id}/substitutions/{sub_id}/decision")
async def decide(
    order_id: UUID, sub_id: UUID, body: DecisionIn,
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> dict[str, Any]:
    status = await decide_substitution(conn, p.retailer_id, order_id, sub_id, p.sub, body.approve)
    await audit_principal(conn, p, f"order.substitution_{status}", entity_type="order_substitution",
                          entity_id=sub_id)
    return await order_detail(conn, p.retailer_id, order_id, shopper_id=p.sub, cipher=svc.cipher)


@router.post("/v1/orders/{order_id}/reorder")
async def reorder(
    order_id: UUID, locale: str = Locale,
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    """One-tap reorder: the original products go onto the active list, re-validated at today's catalogue."""
    from app.ai.search import fetch_products

    o = await conn.fetchrow("SELECT branch_id FROM orders WHERE retailer_id = $1 AND id = $2 AND shopper_id = $3",
                            p.retailer_id, order_id, p.sub)
    if o is None:
        raise not_found("order")
    ctx = await shopper_context(conn, p, o["branch_id"], locale)
    lines = await conn.fetch("SELECT product_id, qty FROM order_items WHERE retailer_id = $1 AND order_id = $2",
                             p.retailer_id, order_id)
    live = await fetch_products(conn, display_context(ctx), [r["product_id"] for r in lines], ai_only=False)
    lid = await get_or_create_active_list(conn, p.retailer_id, p.sub, o["branch_id"], ctx.household_id)
    skipped = []
    for r in lines:
        row = live.get(r["product_id"])
        if row is None:
            skipped.append(str(r["product_id"]))
            continue
        await upsert_item(conn, p.retailer_id, lid, r["product_id"], float(r["qty"]), source="reorder",
                          promoted=bool(row["is_promoted"]), added_by=p.sub, accumulate=True)
    await bump(conn, p.retailer_id, lid)
    lst = await list_for_shopper(conn, p.retailer_id, p.sub, lid)
    return {"list": await render_list(conn, ctx, lst), "skipped": skipped}


# ----------------------------------------------------------------------------- staff

admin_router = APIRouter(prefix="/v1/admin/orders", tags=["admin-orders"])


@admin_router.get("")
async def branch_orders(
    branch_id: UUID, status: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    p: Principal = Depends(require_staff("staff")), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    ensure_branch_access(p, branch_id)
    await ensure_branch(conn, p.retailer_id, branch_id)
    rows = await conn.fetch(
        """SELECT o.id, o.order_no, o.status::text AS status, o.fulfilment::text AS fulfilment, o.total,
                  o.requires_age_check, s.starts_at
           FROM orders o LEFT JOIN fulfilment_slots s ON s.retailer_id = o.retailer_id AND s.id = o.slot_id
           WHERE o.retailer_id = $1 AND o.branch_id = $2 AND ($3::text IS NULL OR o.status::text = $3)
             AND o.order_no NOT LIKE 'tmp-%'
           ORDER BY s.starts_at NULLS LAST, o.created_at LIMIT $4""",
        p.retailer_id, branch_id, status, limit,
    )
    # No shopper PII in the staff queue: order number and contents are enough to pick.
    return {"orders": [{"order_id": str(r["id"]), "order_no": r["order_no"], "status": r["status"],
                        "fulfilment": r["fulfilment"], "total": float(r["total"]),
                        "requires_age_check": r["requires_age_check"],
                        "slot_starts_at": r["starts_at"].isoformat() if r["starts_at"] else None} for r in rows]}


async def _staff_order(conn: asyncpg.Connection, p: Principal, order_id: UUID) -> UUID:
    branch = await order_branch(conn, p.retailer_id, order_id)
    ensure_branch_access(p, branch)
    return branch


@admin_router.get("/{order_id}")
async def staff_order(
    order_id: UUID, p: Principal = Depends(require_staff("staff")), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> dict[str, Any]:
    await _staff_order(conn, p, order_id)
    return await order_detail(conn, p.retailer_id, order_id, shopper_id=None, cipher=svc.cipher)


@admin_router.get("/{order_id}/items/{item_id}/substitutes")
async def suggest(
    order_id: UUID, item_id: UUID, p: Principal = Depends(require_staff("staff")),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    """Suggestions from the substitution engine, filtered by the SHOPPER's household safety profile."""
    await _staff_order(conn, p, order_id)
    pid = await conn.fetchval("SELECT product_id FROM order_items WHERE retailer_id = $1 AND id = $2 AND order_id = $3",
                              p.retailer_id, item_id, order_id)
    if pid is None:
        raise not_found("order item")
    ctx = await order_shopper_context(conn, p.retailer_id, order_id)
    return await get_substitutes(conn, ctx, pid, "out_of_stock", 5)


class ProposeIn(BaseModel):
    product_id: UUID
    quantity: float = Field(default=1, gt=0, le=50)
    reason: str = Field(default="Original item unavailable", max_length=200)


@admin_router.post("/{order_id}/items/{item_id}/substitute", status_code=201)
async def propose(
    order_id: UUID, item_id: UUID, body: ProposeIn,
    p: Principal = Depends(require_staff("staff")), conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> dict[str, Any]:
    await _staff_order(conn, p, order_id)
    ctx = await order_shopper_context(conn, p.retailer_id, order_id)
    if ctx.shopper_id is None:
        raise AppError(409, "no_shopper", "order has no shopper to approve substitutions")
    sid = await propose_substitution(conn, ctx, order_id, item_id, body.product_id, body.quantity, body.reason, p.sub)
    await audit_principal(conn, p, "order.substitution_propose", entity_type="order_substitution", entity_id=sid)
    return await order_detail(conn, p.retailer_id, order_id, shopper_id=None, cipher=svc.cipher)
