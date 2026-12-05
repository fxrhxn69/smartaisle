from __future__ import annotations

from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.core.deps import Services, get_services, require_staff, tenant_db
from app.core.errors import AppError
from app.core.security import Principal
from app.modules.inventory import service
from app.modules.inventory.schemas import ImportResult, InventoryPage, InventoryPatch

router = APIRouter(prefix="/v1/admin", tags=["admin-inventory"])


@router.get("/inventory", response_model=InventoryPage)
async def list_inventory(
    branch_id: UUID,
    status_: Literal["in", "low", "out"] | None = Query(default=None, alias="status"),
    near_expiry_days: int | None = Query(default=None, ge=0, le=365),
    q: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    p: Principal = Depends(require_staff("staff")),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> InventoryPage:
    return await service.list_inventory(conn, p, branch_id=branch_id, status=status_,
                                        near_expiry_days=near_expiry_days, q=q, limit=limit, offset=offset)


@router.patch("/inventory/{branch_id}/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
async def patch_inventory(
    branch_id: UUID,
    product_id: UUID,
    body: InventoryPatch,
    p: Principal = Depends(require_staff("staff")),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> Response:
    await service.patch_inventory(conn, p, branch_id, product_id, body)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/pos/import", response_model=ImportResult)
async def pos_import(
    request: Request,
    p: Principal = Depends(require_staff("manager")),
    conn: asyncpg.Connection = Depends(tenant_db),
    svc: Services = Depends(get_services),
) -> ImportResult:
    """Body: raw CSV (Content-Type: text/csv). See app/adapters/pos_mock_csv.py for columns."""
    if not request.headers.get("content-type", "").startswith("text/csv"):
        raise AppError(415, "unsupported_media_type", "send the file as text/csv")
    payload = bytearray()
    async for chunk in request.stream():
        payload += chunk
        if len(payload) > svc.settings.max_csv_import_bytes:
            raise AppError(413, "payload_too_large", "CSV file is too large")
    return await service.import_inventory_csv(conn, p, svc.pos, bytes(payload))
