from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True)
class InventoryRow:
    line: int
    sku: str
    branch_code: str
    qty_on_hand: Decimal | None
    list_price: Decimal | None
    cost_price: Decimal | None
    aisle: str | None
    shelf: str | None
    low_stock_at: Decimal | None
    next_restock_at: date | None


@dataclass(frozen=True)
class ParseError:
    line: int
    error: str


class PosAdapter(Protocol):
    """Pluggable POS/ERP integration. MVP ships a mock CSV adapter; vendor adapters implement the same."""

    name: str

    def parse_inventory(self, payload: bytes) -> tuple[list[InventoryRow], list[ParseError]]: ...
