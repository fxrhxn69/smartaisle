from __future__ import annotations

from typing import Any
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Query

from app.ai.context import AiContext, load_context, primary_household
from app.core.deps import require_shopper, tenant_db
from app.core.security import Principal
from app.modules.catalogue.service import ensure_branch
from app.modules.lists.service import get_active_list

router = APIRouter(prefix="/v1/lists", tags=["lists"])


async def shopper_context(conn: asyncpg.Connection, p: Principal, branch_id: UUID, locale: str = "en") -> AiContext:
    hid = await primary_household(conn, p.retailer_id, p.sub)
    return await load_context(conn, {
        "retailer_id": p.retailer_id, "branch_id": branch_id, "id": None, "channel": "app", "locale": locale,
        "shopper_id": p.sub, "staff_user_id": None, "household_id": hid, "constraints": {},
    })


@router.get("/active")
async def active_list(
    branch_id: UUID = Query(...), locale: str = Query(default="en", pattern="^(en|bn)$"),
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db),
) -> dict[str, Any]:
    await ensure_branch(conn, p.retailer_id, branch_id)
    ctx = await shopper_context(conn, p, branch_id, locale)
    return await get_active_list(conn, ctx) or {"list_id": None, "items": [], "estimated_total": 0,
                                               "currency": "BDT"}
