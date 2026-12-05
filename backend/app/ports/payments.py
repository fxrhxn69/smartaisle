"""Payment port. SmartAisle never sees card data: online gateways return a hosted-checkout reference only."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True)
class PaymentInit:
    gateway: str          # 'cod' | 'counter' | vendor name
    reference: str | None  # gateway token / hosted-checkout id; never card data
    status: str           # payment_status enum value
    redirect_url: str | None = None


class PaymentGateway(Protocol):
    methods: frozenset[str]

    async def initiate(self, *, order_id: UUID, amount: Decimal, method: str) -> PaymentInit: ...
