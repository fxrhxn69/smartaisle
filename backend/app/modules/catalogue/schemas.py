from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

StockStatus = Literal["in", "low", "out"]

DEPARTMENTS = (
    "grocery", "fresh", "household", "personal_care", "baby", "electronics", "hardware",
    "toys_gifts", "stationery", "pet",
)
Department = Literal[
    "grocery", "fresh", "household", "personal_care", "baby", "electronics", "hardware",
    "toys_gifts", "stationery", "pet",
]


class BranchOut(BaseModel):
    id: UUID
    code: str
    name: str
    address: str | None
    supports: list[str]


class CategoryOut(BaseModel):
    id: UUID
    parent_id: UUID | None
    path: str
    name_en: str
    name_bn: str | None
    department: str


class ProductSummary(BaseModel):
    id: UUID
    sku: str
    name_en: str
    name_bn: str | None
    brand: str | None
    brand_tier: str | None
    category_path: str
    department: str
    unit_size: Decimal
    unit: str
    price: Decimal | None
    stock_status: StockStatus
    aisle: str | None
    shelf: str | None
    next_restock_at: date | None
    diet_tags: list[str]
    allergens: list[str]
    available_qty: Decimal | None = None  # staff only


class ProductPage(BaseModel):
    items: list[ProductSummary]
    limit: int
    offset: int
    has_more: bool


class OtherBranchStock(BaseModel):
    branch_id: UUID
    branch_name: str
    stock_status: StockStatus


class ProductDetail(ProductSummary):
    description: str | None
    attributes: dict[str, Any]
    nutrition: dict[str, Any] | None
    may_contain: list[str]
    use_cases: list[str]
    min_age: int | None
    allergen_warning: list[str]  # household allergens present in this product (shown, never suggested)
    other_branches: list[OtherBranchStock]
