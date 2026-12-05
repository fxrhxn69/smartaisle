"""Orders: slot generation, checkout (price snapshot + conditional stock reservation), cancellation,
shopper-approved substitutions and reorder.

Money rules: `subtotal` is the sum of effective line totals (offer prices already applied); `discount_total` is
the informational saving vs list price; `total = subtotal + delivery_fee`. Prices always come from the live
catalogue at order time, never from the client.

Reservation model: placing an order reserves every line (inventory.qty_reserved, CHECK reserved <= on_hand).
A staff-proposed substitution releases the original line and reserves the proposed product; a rejected or
expired proposal releases it again. Cancelling releases whatever is still held.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

import asyncpg

from app.ai.context import AiContext
from app.ai.sanitize import clean_text
from app.ai.search import fetch_products
from app.core.crypto import FieldCipher
from app.core.errors import AppError, conflict, not_found
from app.modules.lists.service import display_context
from app.ports.payments import PaymentGateway

DHAKA = timezone(timedelta(hours=6), "Asia/Dhaka")  # no DST in Bangladesh
SLOT_WINDOWS: tuple[tuple[int, int], ...] = ((10, 12), (12, 14), (14, 16), (16, 18), (18, 20))
SLOT_CAPACITY = {"pickup": 10, "delivery": 6}
SLOT_DAYS = 4
LEAD_TIME = timedelta(hours=1)
SUB_TTL = timedelta(minutes=30)
CANCELLABLE = ("pending", "confirmed", "awaiting_substitution")
SUBSTITUTABLE = ("confirmed", "picking", "awaiting_substitution")
CENT = Decimal("0.01")


def money(x: Decimal | float | int) -> Decimal:
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


# ----------------------------------------------------------------------------- slots

def slot_windows(today: date, days: int = SLOT_DAYS) -> list[tuple[datetime, datetime]]:
    out = []
    for d in range(days):
        day = today + timedelta(days=d)
        for s, e in SLOT_WINDOWS:
            out.append((datetime(day.year, day.month, day.day, s, tzinfo=DHAKA),
                        datetime(day.year, day.month, day.day, e, tzinfo=DHAKA)))
    return out


async def branch_supports(conn: asyncpg.Connection, rid: UUID, branch_id: UUID) -> list[str]:
    row = await conn.fetchrow(
        "SELECT supports::text[] AS s FROM branches WHERE retailer_id = $1 AND id = $2 AND status = 'active'",
        rid, branch_id,
    )
    if row is None:
        raise not_found("branch")
    return list(row["s"])


async def ensure_slots(conn: asyncpg.Connection, rid: UUID, branch_id: UUID, kind: str, now: datetime) -> None:
    wins = slot_windows(now.astimezone(DHAKA).date())
    await conn.executemany(
        """INSERT INTO fulfilment_slots (retailer_id, branch_id, kind, starts_at, ends_at, capacity)
           VALUES ($1, $2, $3, $4, $5, $6)
           ON CONFLICT (retailer_id, branch_id, kind, starts_at) DO NOTHING""",
        [(rid, branch_id, kind, s, e, SLOT_CAPACITY[kind]) for s, e in wins],
    )


async def list_slots(conn: asyncpg.Connection, rid: UUID, branch_id: UUID, kind: str) -> list[dict[str, Any]]:
    if kind not in SLOT_CAPACITY:
        raise AppError(422, "invalid_fulfilment", "slots exist only for pickup and delivery")
    if kind not in await branch_supports(conn, rid, branch_id):
        raise AppError(422, "fulfilment_unsupported", f"this branch does not offer {kind}")
    now = datetime.now(UTC)
    await ensure_slots(conn, rid, branch_id, kind, now)
    rows = await conn.fetch(
        """SELECT id, starts_at, ends_at, capacity - booked AS free FROM fulfilment_slots
           WHERE retailer_id = $1 AND branch_id = $2 AND kind = $3 AND starts_at > $4 AND booked < capacity
           ORDER BY starts_at""",
        rid, branch_id, kind, now + LEAD_TIME,
    )
    return [{"slot_id": str(r["id"]), "starts_at": r["starts_at"].isoformat(), "ends_at": r["ends_at"].isoformat(),
             "free": r["free"]} for r in rows]


# ----------------------------------------------------------------------------- checkout

@dataclass
class Checkout:
    list_id: UUID
    fulfilment: str          # pickup | delivery
    slot_id: UUID
    payment_method: str      # cash_on_delivery | pay_at_counter
    sub_policy: str = "ask_me"
    address: str | None = None
    channel: str = "app"


async def _reserve(conn: asyncpg.Connection, rid: UUID, branch_id: UUID, product_id: UUID, qty: Decimal,
                   order_id: UUID) -> bool:
    ok = await conn.fetchval(
        """UPDATE inventory SET qty_reserved = qty_reserved + $4, updated_at = now()
           WHERE retailer_id = $1 AND branch_id = $2 AND product_id = $3 AND qty_on_hand - qty_reserved >= $4
           RETURNING 1""",
        rid, branch_id, product_id, qty,
    )
    if ok:
        await conn.execute(
            """INSERT INTO stock_movements (retailer_id, branch_id, product_id, delta, reason, ref_type, ref_id)
               VALUES ($1, $2, $3, $4, 'reserve', 'order', $5)""",
            rid, branch_id, product_id, qty, order_id,
        )
    return bool(ok)


async def _release(conn: asyncpg.Connection, rid: UUID, branch_id: UUID, product_id: UUID, qty: Decimal,
                   order_id: UUID) -> None:
    await conn.execute(
        """UPDATE inventory SET qty_reserved = greatest(0, qty_reserved - $4), updated_at = now()
           WHERE retailer_id = $1 AND branch_id = $2 AND product_id = $3""",
        rid, branch_id, product_id, qty,
    )
    await conn.execute(
        """INSERT INTO stock_movements (retailer_id, branch_id, product_id, delta, reason, ref_type, ref_id)
           VALUES ($1, $2, $3, $4, 'release', 'order', $5)""",
        rid, branch_id, product_id, -qty, order_id,
    )


async def _delivery_fee(conn: asyncpg.Connection, rid: UUID) -> Decimal:
    fee = await conn.fetchval(
        "SELECT coalesce((settings #>> '{fulfilment,delivery_fee}')::numeric, 60) FROM retailers WHERE id = $1", rid)
    return money(fee or 0)


async def place_order(
    conn: asyncpg.Connection, ctx: AiContext, co: Checkout, *, idempotency_key: str, cipher: FieldCipher,
    payments: PaymentGateway,
) -> tuple[UUID, bool]:
    """Returns (order_id, created). Replaying an Idempotency-Key returns the original order."""
    from app.modules.lists.service import list_for_shopper

    rid, sid = ctx.retailer_id, ctx.shopper_id
    assert sid is not None
    if co.fulfilment not in SLOT_CAPACITY:
        raise AppError(422, "invalid_fulfilment", "in-store shopping uses the list; orders are pickup or delivery")
    if co.payment_method not in payments.methods:
        raise AppError(422, "payment_unavailable", "this payment method is not available")
    address = clean_text(co.address or "", 300)
    if co.fulfilment == "delivery" and len(address) < 10:
        raise AppError(422, "address_required", "a delivery address is required")

    # Claim the idempotency key first: a concurrent duplicate blocks on the unique index, then gets the winner.
    oid: UUID | None = await conn.fetchval(
        """INSERT INTO orders (retailer_id, order_no, shopper_id, branch_id, fulfilment, subtotal, total,
                               payment_method, placed_via, idempotency_key, sub_policy, status)
           VALUES ($1, 'tmp-' || gen_random_uuid(), $2, $3, $4, 0, 0, $5, $6, $7, $8, 'pending')
           ON CONFLICT (retailer_id, shopper_id, idempotency_key) DO NOTHING RETURNING id""",
        rid, sid, ctx.branch_id, co.fulfilment, co.payment_method, co.channel, idempotency_key, co.sub_policy,
    )
    if oid is None:
        existing: UUID = await conn.fetchval(
            "SELECT id FROM orders WHERE retailer_id = $1 AND shopper_id = $2 AND idempotency_key = $3",
            rid, sid, idempotency_key,
        )
        return existing, False

    lst = await list_for_shopper(conn, rid, sid, co.list_id, write=True)
    if lst["status"] != "active":
        raise conflict("list_not_active", "this list has already been ordered")
    if lst["branch_id"] != ctx.branch_id:
        raise AppError(422, "branch_mismatch", "the list belongs to another branch")
    if co.fulfilment not in await branch_supports(conn, rid, ctx.branch_id):
        raise AppError(422, "fulfilment_unsupported", f"this branch does not offer {co.fulfilment}")
    lines = await conn.fetch(
        """SELECT product_id, qty FROM shopping_list_items WHERE retailer_id = $1 AND list_id = $2
           ORDER BY product_id""",  # stable lock order across concurrent checkouts
        rid, co.list_id,
    )
    if not lines:
        raise AppError(422, "empty_list", "the list is empty")

    slot = await conn.fetchrow(
        """UPDATE fulfilment_slots SET booked = booked + 1
           WHERE retailer_id = $1 AND id = $2 AND branch_id = $3 AND kind = $4 AND booked < capacity
             AND starts_at > $5 RETURNING starts_at""",
        rid, co.slot_id, ctx.branch_id, co.fulfilment, datetime.now(UTC) + LEAD_TIME,
    )
    if slot is None:
        raise conflict("slot_unavailable", "that time slot is full or no longer available")

    # Live prices; the age gate still applies (unverified shoppers never get restricted items).
    live = await fetch_products(conn, display_context(ctx), [r["product_id"] for r in lines], ai_only=False)
    unavailable: list[dict[str, Any]] = []
    items: list[tuple[UUID, Decimal, Decimal, Decimal]] = []
    subtotal = savings = Decimal(0)
    age_check = False
    for r in lines:
        p = live.get(r["product_id"])
        qty = Decimal(r["qty"])
        if p is None:
            unavailable.append({"product_id": str(r["product_id"]), "reason": "not_available"})
            continue
        if not await _reserve(conn, rid, ctx.branch_id, r["product_id"], qty, oid):
            unavailable.append({"product_id": str(r["product_id"]), "name": p["name_en"], "reason": "out_of_stock"})
            continue
        unit = money(p["offer_price"] if p["offer_price"] is not None else p["list_price"])
        line = money(unit * qty)
        subtotal += line
        savings += money((money(p["list_price"]) - unit) * qty)
        age_check = age_check or bool(p["min_age"])
        items.append((r["product_id"], qty, unit, line))
    if unavailable:
        # Whole transaction rolls back: reservations, slot booking and the order row.
        raise conflict("items_unavailable", "some items can no longer be fulfilled; update your list",
                       {"items": unavailable})

    fee = await _delivery_fee(conn, rid) if co.fulfilment == "delivery" else Decimal(0)
    total = money(subtotal + fee)
    code = await conn.fetchval("SELECT code FROM branches WHERE retailer_id = $1 AND id = $2", rid, ctx.branch_id)
    order_no = f"{code}-{datetime.now(DHAKA):%y%m%d}-{secrets.token_hex(3).upper()}"
    addr_enc = cipher.encrypt(address, retailer_id=rid, purpose="order.address") if co.fulfilment == "delivery" \
        else None
    await conn.execute(
        """UPDATE orders SET order_no = $3, list_id = $4, slot_id = $5, status = 'confirmed', subtotal = $6,
                             discount_total = $7, delivery_fee = $8, total = $9, delivery_address_enc = $10,
                             requires_age_check = $11, updated_at = now()
           WHERE retailer_id = $1 AND id = $2""",
        rid, oid, order_no, co.list_id, co.slot_id, money(subtotal), money(savings), fee, total, addr_enc, age_check,
    )
    await conn.executemany(
        """INSERT INTO order_items (retailer_id, order_id, product_id, qty, unit_price, line_total)
           VALUES ($1, $2, $3, $4, $5, $6)""",
        [(rid, oid, pid, q, u, ln) for pid, q, u, ln in items],
    )
    await conn.execute(
        "UPDATE shopping_lists SET status = 'ordered', updated_at = now() WHERE retailer_id = $1 AND id = $2",
        rid, co.list_id,
    )
    due = slot["starts_at"] - timedelta(minutes=30)
    await conn.execute(
        """INSERT INTO staff_tasks (retailer_id, branch_id, order_id, type, due_at) VALUES ($1, $2, $3, 'pick', $4)""",
        rid, ctx.branch_id, oid, due,
    )
    if age_check:
        await conn.execute(
            """INSERT INTO staff_tasks (retailer_id, branch_id, order_id, type, due_at, notes)
               VALUES ($1, $2, $3, 'verify_age', $4, 'Check ID at handover')""",
            rid, ctx.branch_id, oid, slot["starts_at"],
        )
    pay = await payments.initiate(order_id=oid, amount=total, method=co.payment_method)
    await conn.execute(
        """INSERT INTO payments (retailer_id, order_id, gateway, gateway_ref, amount, status)
           VALUES ($1, $2, $3, $4, $5, $6)""",
        rid, oid, pay.gateway, pay.reference, total, pay.status,
    )
    return oid, True


# ----------------------------------------------------------------------------- reads

async def expire_due(conn: asyncpg.Connection, rid: UUID, order_id: UUID) -> None:
    """Lazy expiry: an unanswered proposal past its deadline counts as rejected (shopper never charged)."""
    rows = await conn.fetch(
        """UPDATE order_substitutions s SET status = 'expired', decided_at = now()
           FROM order_items i
           WHERE s.retailer_id = $1 AND i.retailer_id = $1 AND s.order_item_id = i.id AND i.order_id = $2
             AND s.status = 'proposed' AND s.expires_at <= now()
           RETURNING s.proposed_product_id, s.proposed_qty""",
        rid, order_id,
    )
    if rows:
        branch_id = await conn.fetchval("SELECT branch_id FROM orders WHERE retailer_id = $1 AND id = $2",
                                        rid, order_id)
        for r in rows:
            await _release(conn, rid, branch_id, r["proposed_product_id"], Decimal(r["proposed_qty"]), order_id)
        await _settle_status(conn, rid, order_id)


async def _settle_status(conn: asyncpg.Connection, rid: UUID, order_id: UUID) -> None:
    await conn.execute(
        """UPDATE orders o SET status = 'picking', updated_at = now()
           WHERE o.retailer_id = $1 AND o.id = $2 AND o.status = 'awaiting_substitution'
             AND NOT EXISTS (SELECT 1 FROM order_substitutions s JOIN order_items i
                               ON i.retailer_id = s.retailer_id AND i.id = s.order_item_id
                             WHERE s.retailer_id = $1 AND i.order_id = $2 AND s.status = 'proposed')""",
        rid, order_id,
    )


async def recompute_totals(conn: asyncpg.Connection, rid: UUID, order_id: UUID) -> None:
    await conn.execute(
        """UPDATE orders o SET subtotal = t.sub, total = t.sub + o.delivery_fee, updated_at = now()
           FROM (SELECT coalesce(sum(CASE WHEN i.status IN ('pending', 'picked') THEN i.line_total
                                          WHEN i.status = 'substituted' THEN i.line_total + s.price_diff
                                          ELSE 0 END), 0) AS sub
                 FROM order_items i
                 LEFT JOIN order_substitutions s ON s.retailer_id = i.retailer_id AND s.order_item_id = i.id
                                                AND s.status = 'approved'
                 WHERE i.retailer_id = $1 AND i.order_id = $2) t
           WHERE o.retailer_id = $1 AND o.id = $2""",
        rid, order_id,
    )


def _f(x: Decimal | None) -> float | None:
    return None if x is None else float(x)


async def order_detail(
    conn: asyncpg.Connection, rid: UUID, order_id: UUID, *, shopper_id: UUID | None, cipher: FieldCipher,
    locale: str = "en",
) -> dict[str, Any]:
    """shopper_id set => only that shopper's order (404 otherwise). Staff callers pass None."""
    await expire_due(conn, rid, order_id)
    o = await conn.fetchrow(
        """SELECT o.*, o.status::text AS status_t, o.fulfilment::text AS fulfilment_t, b.name AS branch_name,
                  s.starts_at, s.ends_at
           FROM orders o JOIN branches b ON b.retailer_id = o.retailer_id AND b.id = o.branch_id
           LEFT JOIN fulfilment_slots s ON s.retailer_id = o.retailer_id AND s.id = o.slot_id
           WHERE o.retailer_id = $1 AND o.id = $2 AND ($3::uuid IS NULL OR o.shopper_id = $3)
             AND o.order_no NOT LIKE 'tmp-%'""",
        rid, order_id, shopper_id,
    )
    if o is None:
        raise not_found("order")
    name = "coalesce(nullif(p.name_bn, ''), p.name_en)" if locale == "bn" else "p.name_en"
    items = await conn.fetch(
        f"""SELECT i.id, i.product_id, {name} AS name, i.qty, i.unit_price, i.line_total, i.status, i.picked_qty
            FROM order_items i JOIN products p ON p.retailer_id = i.retailer_id AND p.id = i.product_id
            WHERE i.retailer_id = $1 AND i.order_id = $2 ORDER BY {name}""",  # noqa: S608 - fixed fragments
        rid, order_id,
    )
    subs = await conn.fetch(
        f"""SELECT s.id, s.order_item_id, s.proposed_product_id, {name} AS name, s.proposed_qty, s.price_diff,
                   s.reason, s.status::text AS status, s.expires_at
            FROM order_substitutions s
            JOIN order_items i ON i.retailer_id = s.retailer_id AND i.id = s.order_item_id
            JOIN products p ON p.retailer_id = s.retailer_id AND p.id = s.proposed_product_id
            WHERE s.retailer_id = $1 AND i.order_id = $2 ORDER BY s.created_at""",  # noqa: S608
        rid, order_id,
    )
    address = None
    if shopper_id is not None and o["delivery_address_enc"] is not None:
        address = cipher.decrypt(o["delivery_address_enc"], retailer_id=rid, purpose="order.address")
    return {
        "order_id": str(o["id"]), "order_no": o["order_no"], "status": o["status_t"],
        "fulfilment": o["fulfilment_t"], "branch": o["branch_name"], "branch_id": str(o["branch_id"]),
        "slot": {"starts_at": o["starts_at"].isoformat(), "ends_at": o["ends_at"].isoformat()}
        if o["starts_at"] else None,
        "sub_policy": o["sub_policy"], "payment_method": o["payment_method"], "payment_status": o["payment_status"],
        "subtotal": float(o["subtotal"]), "savings": float(o["discount_total"]),
        "delivery_fee": float(o["delivery_fee"]), "total": float(o["total"]), "currency": "BDT",
        "requires_age_check": o["requires_age_check"], "delivery_address": address,
        "created_at": o["created_at"].isoformat(),
        "cancellable": o["status_t"] in CANCELLABLE,
        "items": [{"item_id": str(i["id"]), "product_id": str(i["product_id"]), "name": i["name"],
                   "quantity": float(i["qty"]), "unit_price": float(i["unit_price"]),
                   "line_total": float(i["line_total"]), "status": i["status"],
                   "picked_qty": _f(i["picked_qty"])} for i in items],
        "substitutions": [{"substitution_id": str(s["id"]), "item_id": str(s["order_item_id"]),
                           "product_id": str(s["proposed_product_id"]), "name": s["name"],
                           "quantity": float(s["proposed_qty"]), "price_diff": float(s["price_diff"]),
                           "reason": s["reason"], "status": s["status"],
                           "expires_at": s["expires_at"].isoformat()} for s in subs],
    }


async def list_orders(conn: asyncpg.Connection, rid: UUID, shopper_id: UUID, limit: int) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """SELECT o.id, o.order_no, o.status::text AS status, o.fulfilment::text AS fulfilment, o.total,
                  o.created_at, s.starts_at, (SELECT count(*) FROM order_items i
                                              WHERE i.retailer_id = o.retailer_id AND i.order_id = o.id) AS n
           FROM orders o LEFT JOIN fulfilment_slots s ON s.retailer_id = o.retailer_id AND s.id = o.slot_id
           WHERE o.retailer_id = $1 AND o.shopper_id = $2 AND o.order_no NOT LIKE 'tmp-%'
           ORDER BY o.created_at DESC LIMIT $3""",
        rid, shopper_id, limit,
    )
    return [{"order_id": str(r["id"]), "order_no": r["order_no"], "status": r["status"],
             "fulfilment": r["fulfilment"], "total": float(r["total"]), "items": r["n"],
             "slot_starts_at": r["starts_at"].isoformat() if r["starts_at"] else None,
             "created_at": r["created_at"].isoformat()} for r in rows]


# ----------------------------------------------------------------------------- cancel

async def cancel_order(conn: asyncpg.Connection, rid: UUID, order_id: UUID, shopper_id: UUID) -> None:
    o = await conn.fetchrow(
        """SELECT id, branch_id, slot_id, status::text AS status FROM orders
           WHERE retailer_id = $1 AND id = $2 AND shopper_id = $3 FOR UPDATE""",
        rid, order_id, shopper_id,
    )
    if o is None:
        raise not_found("order")
    if o["status"] not in CANCELLABLE:
        raise conflict("not_cancellable", "this order is already being picked or completed")
    held = await conn.fetch(
        """SELECT product_id, qty FROM order_items WHERE retailer_id = $1 AND order_id = $2
             AND status IN ('pending', 'picked')
           UNION ALL
           SELECT s.proposed_product_id, s.proposed_qty FROM order_substitutions s
           JOIN order_items i ON i.retailer_id = s.retailer_id AND i.id = s.order_item_id
           WHERE s.retailer_id = $1 AND i.order_id = $2 AND s.status IN ('proposed', 'approved')""",
        rid, order_id,
    )
    for h in held:
        await _release(conn, rid, o["branch_id"], h["product_id"], Decimal(h["qty"]), order_id)
    await conn.execute(
        """UPDATE order_substitutions s SET status = 'rejected', decided_at = now() FROM order_items i
           WHERE s.retailer_id = $1 AND i.retailer_id = $1 AND i.id = s.order_item_id AND i.order_id = $2
             AND s.status = 'proposed'""",
        rid, order_id,
    )
    if o["slot_id"]:
        await conn.execute(
            "UPDATE fulfilment_slots SET booked = greatest(0, booked - 1) WHERE retailer_id = $1 AND id = $2",
            rid, o["slot_id"],
        )
    await conn.execute(
        "UPDATE orders SET status = 'cancelled', updated_at = now() WHERE retailer_id = $1 AND id = $2", rid, order_id)
    await conn.execute(
        "UPDATE staff_tasks SET status = 'cancelled', updated_at = now() WHERE retailer_id = $1 AND order_id = $2 "
        "AND status IN ('open', 'in_progress')", rid, order_id)
    await conn.execute(
        "UPDATE payments SET status = 'failed', updated_at = now() WHERE retailer_id = $1 AND order_id = $2 "
        "AND status IN ('unpaid', 'pending')", rid, order_id)


# ----------------------------------------------------------------------------- substitutions

async def propose_substitution(
    conn: asyncpg.Connection, ctx: AiContext, order_id: UUID, item_id: UUID, product_id: UUID, qty: float,
    reason: str, staff_id: UUID,
) -> UUID:
    """Staff proposal. `ctx` is the SHOPPER's household context: unsafe products are refused outright."""
    rid = ctx.retailer_id
    o = await conn.fetchrow(
        """SELECT id, branch_id, status::text AS status, sub_policy::text AS sub_policy FROM orders
           WHERE retailer_id = $1 AND id = $2 FOR UPDATE""",
        rid, order_id,
    )
    if o is None:
        raise not_found("order")
    if o["sub_policy"] == "no_substitutions":
        raise conflict("substitutions_declined", "the shopper chose no substitutions for this order")
    if o["status"] not in SUBSTITUTABLE:
        raise conflict("order_not_substitutable", f"order is {o['status']}")
    item = await conn.fetchrow(
        """SELECT id, product_id, qty, line_total, status FROM order_items
           WHERE retailer_id = $1 AND id = $2 AND order_id = $3 FOR UPDATE""",
        rid, item_id, order_id,
    )
    if item is None:
        raise not_found("order item")
    if item["status"] != "pending":
        raise conflict("item_not_pending", "this line already has a substitution or was picked")
    if product_id == item["product_id"]:
        raise AppError(422, "same_product", "propose a different product")
    safe = await fetch_products(conn, ctx, [product_id], ai_only=False)
    p = safe.get(product_id)
    if p is None:
        raise AppError(422, "unsafe_or_unavailable",
                       "product is unavailable or conflicts with the shopper's allergy, diet or age profile")
    q = Decimal(str(max(1, round(qty))))
    if not await _reserve(conn, rid, o["branch_id"], product_id, q, order_id):
        raise conflict("out_of_stock", "not enough stock of the proposed product")
    await _release(conn, rid, o["branch_id"], item["product_id"], Decimal(item["qty"]), order_id)
    unit = money(p["offer_price"] if p["offer_price"] is not None else p["list_price"])
    diff = money(unit * q - Decimal(item["line_total"]))
    sid: UUID = await conn.fetchval(
        """INSERT INTO order_substitutions (retailer_id, order_item_id, proposed_product_id, proposed_qty, price_diff,
                                            reason, proposed_by, expires_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7, now() + $8::interval) RETURNING id""",
        rid, item_id, product_id, q, diff, clean_text(reason, 200) or "Original item unavailable", staff_id, SUB_TTL,
    )
    await conn.execute("UPDATE order_items SET status = 'unavailable' WHERE retailer_id = $1 AND id = $2",
                       rid, item_id)
    await conn.execute(
        "UPDATE orders SET status = 'awaiting_substitution', updated_at = now() WHERE retailer_id = $1 AND id = $2",
        rid, order_id,
    )
    await recompute_totals(conn, rid, order_id)
    return sid


async def decide_substitution(
    conn: asyncpg.Connection, rid: UUID, order_id: UUID, sub_id: UUID, shopper_id: UUID, approve: bool
) -> str:
    owner = await conn.fetchval(
        "SELECT branch_id FROM orders WHERE retailer_id = $1 AND id = $2 AND shopper_id = $3 FOR UPDATE",
        rid, order_id, shopper_id,
    )
    if owner is None:
        raise not_found("order")
    await expire_due(conn, rid, order_id)
    s = await conn.fetchrow(
        """SELECT s.id, s.order_item_id, s.proposed_product_id, s.proposed_qty, s.status::text AS status
           FROM order_substitutions s JOIN order_items i ON i.retailer_id = s.retailer_id AND i.id = s.order_item_id
           WHERE s.retailer_id = $1 AND s.id = $2 AND i.order_id = $3 FOR UPDATE OF s""",
        rid, sub_id, order_id,
    )
    if s is None:
        raise not_found("substitution")
    if s["status"] != "proposed":
        raise conflict(f"substitution_{s['status']}", f"this substitution is already {s['status']}")
    status = "approved" if approve else "rejected"
    await conn.execute(
        "UPDATE order_substitutions SET status = $3, decided_at = now() WHERE retailer_id = $1 AND id = $2",
        rid, sub_id, status,
    )
    if approve:
        await conn.execute("UPDATE order_items SET status = 'substituted' WHERE retailer_id = $1 AND id = $2",
                           rid, s["order_item_id"])
    else:
        await _release(conn, rid, owner, s["proposed_product_id"], Decimal(s["proposed_qty"]), order_id)
    await recompute_totals(conn, rid, order_id)
    await _settle_status(conn, rid, order_id)
    return status


async def order_shopper_context(conn: asyncpg.Connection, rid: UUID, order_id: UUID) -> AiContext:
    from app.ai.context import load_context, primary_household

    o = await conn.fetchrow("SELECT shopper_id, branch_id FROM orders WHERE retailer_id = $1 AND id = $2",
                            rid, order_id)
    if o is None:
        raise not_found("order")
    hid = await primary_household(conn, rid, o["shopper_id"])
    return await load_context(conn, {
        "retailer_id": rid, "branch_id": o["branch_id"], "id": None, "channel": "app", "locale": "en",
        "shopper_id": o["shopper_id"], "staff_user_id": None, "household_id": hid, "constraints": {},
    })


async def order_branch(conn: asyncpg.Connection, rid: UUID, order_id: UUID) -> UUID:
    b: UUID | None = await conn.fetchval("SELECT branch_id FROM orders WHERE retailer_id = $1 AND id = $2",
                                         rid, order_id)
    if b is None:
        raise not_found("order")
    return b
