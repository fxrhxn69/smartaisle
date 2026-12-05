from __future__ import annotations

from typing import Any
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.ai.context import AiContext, load_context, primary_household
from app.core.audit import audit_principal
from app.core.deps import require_shopper, tenant_db
from app.core.errors import not_found
from app.core.security import Principal
from app.modules.catalogue.service import ensure_branch
from app.modules.lists.service import (
    active_list_row,
    allergen_warning,
    bump,
    check_version,
    get_active_list,
    get_or_create_active_list,
    list_for_shopper,
    product_for_shopper,
    render_list,
    upsert_item,
)

router = APIRouter(prefix="/v1/lists", tags=["lists"])
Locale = Query(default="en", pattern="^(en|bn)$")


async def shopper_context(conn: asyncpg.Connection, p: Principal, branch_id: UUID, locale: str = "en") -> AiContext:
    hid = await primary_household(conn, p.retailer_id, p.sub)
    return await load_context(conn, {
        "retailer_id": p.retailer_id, "branch_id": branch_id, "id": None, "channel": "app", "locale": locale,
        "shopper_id": p.sub, "staff_user_id": None, "household_id": hid, "constraints": {},
    })


class AddItemIn(BaseModel):
    product_id: UUID
    quantity: float = Field(default=1, gt=0, le=50)
    expected_version: int | None = None


class ActiveAddIn(AddItemIn):
    branch_id: UUID


class PatchItemIn(BaseModel):
    quantity: float | None = Field(default=None, gt=0, le=50)
    checked: bool | None = None
    expected_version: int | None = None


EMPTY: dict[str, Any] = {"list_id": None, "items": [], "estimated_total": 0, "savings": 0, "currency": "BDT"}


@router.get("/active")
async def active_list(
    branch_id: UUID = Query(...), locale: str = Locale,
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    await ensure_branch(conn, p.retailer_id, branch_id)
    ctx = await shopper_context(conn, p, branch_id, locale)
    return await get_active_list(conn, ctx) or {**EMPTY, "version": 0}


async def _add(conn: asyncpg.Connection, p: Principal, ctx: AiContext, lst: asyncpg.Record,
               body: AddItemIn) -> dict[str, Any]:
    check_version(lst, body.expected_version)
    row = await product_for_shopper(conn, ctx, body.product_id)
    await upsert_item(conn, p.retailer_id, lst["id"], body.product_id, body.quantity, source="browse",
                      promoted=bool(row["is_promoted"]), added_by=p.sub)
    await bump(conn, p.retailer_id, lst["id"])
    warn = allergen_warning(ctx, row)
    if warn:
        # Shopper overrode a household allergen warning: record it (no product text, codes only).
        await audit_principal(conn, p, "list.allergen_override", entity_type="product", entity_id=body.product_id,
                              metadata={"allergens": warn})
    fresh = await list_for_shopper(conn, p.retailer_id, p.sub, lst["id"])
    return {"list": await render_list(conn, ctx, fresh), "allergen_warning": warn}


@router.post("/active/items")
async def add_to_active(
    body: ActiveAddIn, locale: str = Locale,
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    await ensure_branch(conn, p.retailer_id, body.branch_id)
    ctx = await shopper_context(conn, p, body.branch_id, locale)
    lst = await active_list_row(conn, ctx)
    if lst is None:
        lid = await get_or_create_active_list(conn, p.retailer_id, p.sub, body.branch_id, ctx.household_id)
        lst = await list_for_shopper(conn, p.retailer_id, p.sub, lid, write=True)
    return await _add(conn, p, ctx, lst, body)


async def _writable(conn: asyncpg.Connection, p: Principal, list_id: UUID, locale: str
                    ) -> tuple[asyncpg.Record, AiContext]:
    lst = await list_for_shopper(conn, p.retailer_id, p.sub, list_id, write=True)
    return lst, await shopper_context(conn, p, lst["branch_id"], locale)


@router.get("/{list_id}")
async def get_list(
    list_id: UUID, locale: str = Locale,
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    lst = await list_for_shopper(conn, p.retailer_id, p.sub, list_id)
    return await render_list(conn, await shopper_context(conn, p, lst["branch_id"], locale), lst)


@router.post("/{list_id}/items")
async def add_item(
    list_id: UUID, body: AddItemIn, locale: str = Locale,
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    lst, ctx = await _writable(conn, p, list_id, locale)
    return await _add(conn, p, ctx, lst, body)


@router.patch("/{list_id}/items/{product_id}")
async def patch_item(
    list_id: UUID, product_id: UUID, body: PatchItemIn, locale: str = Locale,
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    lst, ctx = await _writable(conn, p, list_id, locale)
    check_version(lst, body.expected_version)
    import math

    qty = None if body.quantity is None else min(50, max(1, math.ceil(body.quantity - 1e-9)))
    done = await conn.fetchval(
        """UPDATE shopping_list_items SET qty = coalesce($4, qty), checked = coalesce($5, checked)
           WHERE retailer_id = $1 AND list_id = $2 AND product_id = $3 RETURNING 1""",
        p.retailer_id, list_id, product_id, qty, body.checked,
    )
    if not done:
        raise not_found("list item")
    await bump(conn, p.retailer_id, list_id)
    return await render_list(conn, ctx, await list_for_shopper(conn, p.retailer_id, p.sub, list_id))


@router.delete("/{list_id}/items/{product_id}")
async def delete_item(
    list_id: UUID, product_id: UUID, expected_version: int | None = Query(default=None), locale: str = Locale,
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    lst, ctx = await _writable(conn, p, list_id, locale)
    check_version(lst, expected_version)
    done = await conn.fetchval(
        "DELETE FROM shopping_list_items WHERE retailer_id = $1 AND list_id = $2 AND product_id = $3 RETURNING 1",
        p.retailer_id, list_id, product_id,
    )
    if not done:
        raise not_found("list item")
    await bump(conn, p.retailer_id, list_id)
    return await render_list(conn, ctx, await list_for_shopper(conn, p.retailer_id, p.sub, list_id))
