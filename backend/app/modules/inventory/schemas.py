from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class InventoryRowOut(BaseModel):
    branch_id: UUID
    product_id: UUID
    sku: str
    name_en: str
    department: str
    qty_on_hand: Decimal
    qty_reserved: Decimal
    available: Decimal
    low_stock_at: Decimal
    stock_status: Literal["in", "low", "out"]
    aisle: str | None
    shelf: str | None
    next_restock_at: date | None
    nearest_expiry: date | None
    list_price: Decimal | None
    synced_at: str | None = None


class InventoryPage(BaseModel):
    items: list[InventoryRowOut]
    limit: int
    offset: int
    has_more: bool


class InventoryPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    qty_on_hand: Decimal | None = Field(default=None, ge=0, le=10_000_000)
    low_stock_at: Decimal | None = Field(default=None, ge=0, le=1_000_000)
    aisle: str | None = Field(default=None, max_length=32)
    shelf: str | None = Field(default=None, max_length=32)
    next_restock_at: date | None = None
    reason: str = Field(default="manual_count", pattern=r"^[a-z_]{3,32}$")


class ImportError_(BaseModel):
    line: int
    error: str


class ImportResult(BaseModel):
    run_id: UUID
    rows: int
    upserted: int
    price_changes: int
    errors: list[ImportError_]
