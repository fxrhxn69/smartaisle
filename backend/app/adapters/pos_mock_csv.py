"""Mock POS adapter: inventory/price feed as CSV.

Header (order-insensitive): sku, branch_code, qty_on_hand, list_price, cost_price, aisle, shelf,
low_stock_at, next_restock_at. Only sku and branch_code are required; empty cells mean "unchanged".
"""

from __future__ import annotations

import csv
import io
from datetime import date
from decimal import Decimal, InvalidOperation

from app.ports.pos import InventoryRow, ParseError

REQUIRED = {"sku", "branch_code"}
KNOWN = REQUIRED | {
    "qty_on_hand", "list_price", "cost_price", "aisle", "shelf", "low_stock_at", "next_restock_at",
}
MAX_ROWS = 50_000


def _dec(v: str | None, field: str, *, min_value: Decimal = Decimal(0)) -> Decimal | None:
    if v is None or v.strip() == "":
        return None
    try:
        d = Decimal(v.strip())
    except InvalidOperation as exc:
        raise ValueError(f"{field} is not a number") from exc
    if not d.is_finite() or d < min_value or d > Decimal("100000000"):
        raise ValueError(f"{field} out of range")
    return d


def _text(v: str | None, maxlen: int = 32) -> str | None:
    if v is None or v.strip() == "":
        return None
    s = v.strip()
    if len(s) > maxlen:
        raise ValueError("text value too long")
    return s


class MockCsvPosAdapter:
    name = "mock_csv"

    def parse_inventory(self, payload: bytes) -> tuple[list[InventoryRow], list[ParseError]]:
        try:
            text = payload.decode("utf-8-sig")
        except UnicodeDecodeError:
            return [], [ParseError(0, "file must be UTF-8")]
        reader = csv.DictReader(io.StringIO(text))
        header = {h.strip() for h in (reader.fieldnames or [])}
        if not REQUIRED <= header:
            return [], [ParseError(1, f"missing columns: {sorted(REQUIRED - header)}")]
        unknown = header - KNOWN
        if unknown:
            return [], [ParseError(1, f"unknown columns: {sorted(unknown)}")]

        rows: list[InventoryRow] = []
        errors: list[ParseError] = []
        for i, raw in enumerate(reader, start=2):
            if i - 1 > MAX_ROWS:
                errors.append(ParseError(i, f"more than {MAX_ROWS} rows"))
                break
            r = {k.strip(): v for k, v in raw.items() if k is not None}
            try:
                sku = _text(r.get("sku"), 64)
                branch = _text(r.get("branch_code"), 32)
                if not sku or not branch:
                    raise ValueError("sku and branch_code are required")
                restock = _text(r.get("next_restock_at"), 10)
                rows.append(
                    InventoryRow(
                        line=i,
                        sku=sku,
                        branch_code=branch,
                        qty_on_hand=_dec(r.get("qty_on_hand"), "qty_on_hand"),
                        list_price=_dec(r.get("list_price"), "list_price"),
                        cost_price=_dec(r.get("cost_price"), "cost_price"),
                        aisle=_text(r.get("aisle")),
                        shelf=_text(r.get("shelf")),
                        low_stock_at=_dec(r.get("low_stock_at"), "low_stock_at"),
                        next_restock_at=date.fromisoformat(restock) if restock else None,
                    )
                )
            except ValueError as exc:
                errors.append(ParseError(i, str(exc)))
        return rows, errors
