"""Offline payments: cash on delivery and pay at the counter. No online gateway is configured in the MVP."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from app.ports.payments import PaymentInit


class OfflinePayments:
    methods = frozenset({"cash_on_delivery", "pay_at_counter"})

    async def initiate(self, *, order_id: UUID, amount: Decimal, method: str) -> PaymentInit:
        if method not in self.methods:
            raise ValueError("unsupported payment method")
        return PaymentInit(gateway="cod" if method == "cash_on_delivery" else "counter", reference=None,
                           status="pending")
