from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Literal
from uuid import UUID

import asyncpg

from app.core.audit import audit_principal
from app.core.deps import ensure_branch_access
from app.core.errors import AppError, not_found
from app.core.security import Principal
from app.modules.catalogue.service import ensure_branch, escape_like, stock_status
from app.modules.inventory.schemas import (
    ImportError_,
    ImportResult,
    InventoryPage,
    InventoryPatch,
    InventoryRowOut,
)
from app.ports.pos import InventoryRow, PosAdapter


async def list_inventory(
    conn: asyncpg.Connection,
    p: Principal,
    *,
    branch_id: UUID,
    status: Literal["in", "low", "out"] | None,
    near_expiry_days: int | None,
    q: str | None,
    limit: int,
    offset: int,
) -> InventoryPage:
    rid = p.retailer_id
    ensure_branch_access(p, branch_id)
    await ensure_branch(conn, rid, branch_id)
    rows = await conn.fetch(
        """
        WITH inv AS (
          SELECT i.branch_id, i.product_id, pr.sku, pr.name_en, c.department, i.qty_on_hand, i.qty_reserved,
                 (i.qty_on_hand - i.qty_reserved) AS available, i.low_stock_at, i.aisle, i.shelf,
                 i.next_restock_at, i.synced_at,
                 (SELECT min(b.expires_on) FROM inventory_batches b
                   WHERE b.retailer_id = i.retailer_id AND b.branch_id = i.branch_id
                     AND b.product_id = i.product_id AND b.qty > 0) AS nearest_expiry,
                 (SELECT pp.list_price FROM product_prices pp
                   WHERE pp.retailer_id = i.retailer_id AND pp.branch_id = i.branch_id
                     AND pp.product_id = i.product_id AND pp.valid_from <= now()
                     AND (pp.valid_to IS NULL OR pp.valid_to > now())
                   ORDER BY pp.valid_from DESC LIMIT 1) AS list_price
          FROM inventory i
          JOIN products pr ON pr.retailer_id = i.retailer_id AND pr.id = i.product_id
          JOIN categories c ON c.retailer_id = pr.retailer_id AND c.id = pr.category_id
          WHERE i.retailer_id = $1 AND i.branch_id = $2
            AND ($3::text IS NULL OR pr.name_en ILIKE $8 OR pr.sku = $3)
        )
        SELECT * FROM inv
        WHERE ($4::text IS NULL
               OR ($4 = 'out' AND available <= 0)
               OR ($4 = 'low' AND available > 0 AND available <= low_stock_at)
               OR ($4 = 'in'  AND available > low_stock_at))
          AND ($5::int IS NULL OR nearest_expiry <= current_date + $5)
        ORDER BY available ASC, name_en
        LIMIT $6 OFFSET $7""",
        rid,
        branch_id,
        q,
        status,
        near_expiry_days,
        limit + 1,
        offset,
        f"%{escape_like(q)}%" if q else None,
    )
    items = []
    for r in rows[:limit]:
        d = dict(r)
        d["stock_status"] = stock_status(d["available"], d["low_stock_at"])
        d["synced_at"] = d["synced_at"].isoformat() if d["synced_at"] else None
        items.append(InventoryRowOut(**d))
    return InventoryPage(items=items, limit=limit, offset=offset, has_more=len(rows) > limit)


async def patch_inventory(
    conn: asyncpg.Connection, p: Principal, branch_id: UUID, product_id: UUID, body: InventoryPatch
) -> None:
    rid = p.retailer_id
    ensure_branch_access(p, branch_id)
    if body.aisle is not None or body.shelf is not None or body.low_stock_at is not None:
        if not p.has_role("manager"):
            raise AppError(403, "forbidden", "only managers can change locations or thresholds")
    cur = await conn.fetchrow(
        "SELECT qty_on_hand FROM inventory WHERE retailer_id = $1 AND branch_id = $2 AND product_id = $3 FOR UPDATE",
        rid,
        branch_id,
        product_id,
    )
    if cur is None:
        raise not_found("inventory record")
    changes = body.model_dump(exclude_unset=True, exclude={"reason"})
    if not changes:
        return
    await conn.execute(
        """UPDATE inventory SET
             qty_on_hand     = coalesce($4, qty_on_hand),
             low_stock_at    = coalesce($5, low_stock_at),
             aisle           = CASE WHEN $8 THEN $6 ELSE aisle END,
             shelf           = CASE WHEN $9 THEN $7 ELSE shelf END,
             next_restock_at = CASE WHEN $11 THEN $10 ELSE next_restock_at END
           WHERE retailer_id = $1 AND branch_id = $2 AND product_id = $3""",
        rid,
        branch_id,
        product_id,
        body.qty_on_hand,
        body.low_stock_at,
        body.aisle,
        body.shelf,
        "aisle" in changes,
        "shelf" in changes,
        body.next_restock_at,
        "next_restock_at" in changes,
    )
    if body.qty_on_hand is not None and body.qty_on_hand != cur["qty_on_hand"]:
        await conn.execute(
            """INSERT INTO stock_movements (retailer_id, branch_id, product_id, delta, reason, ref_type, ref_id)
               VALUES ($1, $2, $3, $4, $5, 'staff', $6)""",
            rid,
            branch_id,
            product_id,
            body.qty_on_hand - cur["qty_on_hand"],
            body.reason,
            p.sub,
        )
    await audit_principal(
        conn,
        p,
        "inventory.update",
        entity_type="inventory",
        entity_id=product_id,
        metadata={"branch_id": str(branch_id), "fields": sorted(changes)},
    )


async def import_inventory_csv(
    conn: asyncpg.Connection, p: Principal, adapter: PosAdapter, payload: bytes
) -> ImportResult:
    rid = p.retailer_id
    rows, parse_errors = adapter.parse_inventory(payload)
    errors = [ImportError_(line=e.line, error=e.error) for e in parse_errors]
    run_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO pos_sync_runs (id, retailer_id, adapter, kind, status) VALUES ($1, $2, $3, 'inventory', 'running')",
        run_id,
        rid,
        adapter.name,
    )
    branches = {
        r["code"]: r["id"]
        for r in await conn.fetch("SELECT code, id FROM branches WHERE retailer_id = $1", rid)
    }
    skus = {
        r["sku"]: r["id"]
        for r in await conn.fetch("SELECT sku, id FROM products WHERE retailer_id = $1", rid)
    }
    upserted = price_changes = 0
    for row in rows:
        branch_id = branches.get(row.branch_code)
        product_id = skus.get(row.sku)
        if branch_id is None or product_id is None:
            errors.append(ImportError_(line=row.line, error="unknown branch_code or sku"))
            continue
        if not p.can_access_branch(branch_id):
            errors.append(ImportError_(line=row.line, error="no access to branch"))
            continue
        try:
            price_changes += await _upsert_row(conn, rid, branch_id, product_id, row, run_id)
            upserted += 1
        except AppError as exc:
            errors.append(ImportError_(line=row.line, error=exc.message))
    status = "succeeded" if not errors else ("partial" if upserted else "failed")
    await conn.execute(
        "UPDATE pos_sync_runs SET status = $2, stats = $3, finished_at = now() WHERE id = $1",
        run_id,
        status,
        {"rows": len(rows), "upserted": upserted, "errors": len(errors)},
    )
    await audit_principal(
        conn,
        p,
        "pos.import",
        entity_type="pos_sync_run",
        entity_id=run_id,
        metadata={"rows": len(rows), "errors": len(errors)},
    )
    return ImportResult(
        run_id=run_id, rows=len(rows), upserted=upserted, price_changes=price_changes, errors=errors[:200]
    )


async def _upsert_row(
    conn: asyncpg.Connection, rid: UUID, branch_id: UUID, product_id: UUID, row: InventoryRow, run_id: UUID
) -> int:
    changes = 0
    async with conn.transaction():  # savepoint per row: one bad row never aborts the import
        prev = await conn.fetchval(
            "SELECT qty_on_hand FROM inventory WHERE retailer_id=$1 AND branch_id=$2 AND product_id=$3",
            rid,
            branch_id,
            product_id,
        )
        await conn.execute(
            """INSERT INTO inventory (retailer_id, branch_id, product_id, qty_on_hand, low_stock_at, aisle,
                                          shelf, next_restock_at, synced_at)
                   VALUES ($1, $2, $3, coalesce($4, 0), coalesce($5, 5), $6, $7, $8, now())
                   ON CONFLICT (retailer_id, branch_id, product_id) DO UPDATE SET
                     qty_on_hand = coalesce($4, inventory.qty_on_hand),
                     low_stock_at = coalesce($5, inventory.low_stock_at),
                     aisle = coalesce($6, inventory.aisle),
                     shelf = coalesce($7, inventory.shelf),
                     next_restock_at = coalesce($8, inventory.next_restock_at),
                     synced_at = now()""",
            rid,
            branch_id,
            product_id,
            row.qty_on_hand,
            row.low_stock_at,
            row.aisle,
            row.shelf,
            row.next_restock_at,
        )
        if row.qty_on_hand is not None and prev is not None and row.qty_on_hand != prev:
            await conn.execute(
                """INSERT INTO stock_movements (retailer_id, branch_id, product_id, delta, reason, ref_type,
                                                    ref_id) VALUES ($1, $2, $3, $4, 'pos_sync', 'pos_sync_run', $5)""",
                rid,
                branch_id,
                product_id,
                row.qty_on_hand - prev,
                run_id,
            )
        if row.list_price is not None:
            changes = await _set_price(conn, rid, branch_id, product_id, row.list_price, row.cost_price)
    return changes


async def _set_price(
    conn: asyncpg.Connection,
    rid: UUID,
    branch_id: UUID,
    product_id: UUID,
    price: Decimal,
    cost: Decimal | None,
) -> int:
    cur = await conn.fetchrow(
        """SELECT id, list_price, cost_price FROM product_prices
           WHERE retailer_id = $1 AND branch_id = $2 AND product_id = $3 AND valid_to IS NULL
           ORDER BY valid_from DESC LIMIT 1""",
        rid,
        branch_id,
        product_id,
    )
    new_cost = cost if cost is not None else (cur["cost_price"] if cur else None)
    if new_cost is None:
        raise AppError(422, "cost_required", "cost_price is required for a new price")
    if cur and cur["list_price"] == price and cur["cost_price"] == new_cost:
        return 0
    if cur:
        await conn.execute("UPDATE product_prices SET valid_to = now() WHERE id = $1", cur["id"])
    await conn.execute(
        """INSERT INTO product_prices (retailer_id, product_id, branch_id, list_price, cost_price)
           VALUES ($1, $2, $3, $4, $5)""",
        rid,
        product_id,
        branch_id,
        price,
        new_cost,
    )
    return 1
