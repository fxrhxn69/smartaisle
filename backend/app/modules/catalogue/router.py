from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Path, Query

from app.core.deps import get_principal, tenant_db
from app.core.security import Principal
from app.modules.catalogue import service
from app.modules.catalogue.schemas import BranchOut, CategoryOut, Department, ProductDetail, ProductPage

router = APIRouter(prefix="/v1", tags=["catalogue"])


@router.get("/branches", response_model=list[BranchOut])
async def branches(
    p: Principal = Depends(get_principal), conn: asyncpg.Connection = Depends(tenant_db)
) -> list[BranchOut]:
    return await service.list_branches(conn, p.retailer_id)


@router.get("/catalogue/categories", response_model=list[CategoryOut])
async def categories(
    p: Principal = Depends(get_principal), conn: asyncpg.Connection = Depends(tenant_db)
) -> list[CategoryOut]:
    return await service.list_categories(conn, p.retailer_id)


@router.get("/catalogue/products", response_model=ProductPage)
async def search_products(
    branch_id: UUID,
    q: str | None = Query(default=None, max_length=200),
    category_id: UUID | None = None,
    department: Department | None = None,
    max_price: Decimal | None = Query(default=None, ge=0, le=10_000_000),
    diet: list[str] = Query(default=[], max_length=5),
    in_stock_only: bool = False,
    limit: int = Query(default=24, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10_000),
    p: Principal = Depends(get_principal),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> ProductPage:
    return await service.search_products(
        conn, p, branch_id=branch_id, q=q, category_id=category_id, department=department,
        max_price=max_price, diet=[d[:32] for d in diet], in_stock_only=in_stock_only, limit=limit,
        offset=offset,
    )


@router.get("/catalogue/products/{product_id}", response_model=ProductDetail)
async def product_detail(
    product_id: UUID,
    branch_id: UUID,
    p: Principal = Depends(get_principal),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> ProductDetail:
    return await service.get_product(conn, p, product_id=product_id, barcode=None, branch_id=branch_id)


@router.get("/catalogue/barcode/{code}", response_model=ProductDetail)
async def by_barcode(
    branch_id: UUID,
    code: str = Path(pattern=r"^[0-9A-Za-z\-]{4,32}$"),
    p: Principal = Depends(get_principal),
    conn: asyncpg.Connection = Depends(tenant_db),
) -> ProductDetail:
    return await service.get_product(conn, p, product_id=None, barcode=code, branch_id=branch_id)
