"""FastAPI dependencies: services container, authentication, RBAC, tenant-scoped DB transaction."""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from uuid import UUID

import asyncpg
import jwt
from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.asyncio import Redis

from app.adapters.sms_console import ConsoleSms
from app.ai.embeddings import EmbeddingProvider
from app.ai.llm import LlmClient
from app.core.config import Settings
from app.core.crypto import FieldCipher, Hasher
from app.core.db import anon_tx, tenant_tx
from app.core.errors import AppError, forbidden, unauthorized
from app.core.ratelimit import RateLimiter
from app.core.security import Principal, StaffRole, decode_access_token
from app.ports.payments import PaymentGateway
from app.ports.pos import PosAdapter
from app.ports.sms import SmsProvider


@dataclass
class Services:
    settings: Settings
    pool: asyncpg.Pool
    redis: Redis
    cipher: FieldCipher
    hasher: Hasher
    limiter: RateLimiter
    sms: SmsProvider | ConsoleSms
    pos: PosAdapter
    embedder: EmbeddingProvider
    llm: LlmClient | None = None  # None when no AI provider is configured
    payments: PaymentGateway = field(default_factory=lambda: _offline_payments())


def _offline_payments() -> PaymentGateway:
    from app.adapters.payments_offline import OfflinePayments

    return OfflinePayments()


@dataclass(frozen=True)
class Tenant:
    id: UUID
    settings: dict[str, object]
    default_locale: str


def get_services(request: Request) -> Services:
    svc: Services = request.app.state.services
    return svc


def client_ip(request: Request) -> str:
    # Behind the proxy uvicorn runs with --proxy-headers so request.client is the real client.
    return request.client.host if request.client else "unknown"


async def resolve_tenant(svc: Services, slug: str) -> Tenant:
    if not slug or len(slug) > 64:
        raise AppError(404, "unknown_retailer", "retailer not found")
    async with anon_tx(svc.pool) as conn:
        row = await conn.fetchrow(
            "SELECT id, status, settings, default_locale FROM resolve_retailer($1)", slug
        )
    if row is None or row["status"] != "active":
        raise AppError(404, "unknown_retailer", "retailer not found")
    return Tenant(id=row["id"], settings=row["settings"] or {}, default_locale=row["default_locale"])


async def tenant_from_header(
    svc: Services = Depends(get_services),
    x_retailer_slug: str = Header(..., alias="X-Retailer-Slug"),
) -> Tenant:
    return await resolve_tenant(svc, x_retailer_slug.strip().lower())


_bearer = HTTPBearer(auto_error=False)


async def get_principal(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    svc: Services = Depends(get_services),
) -> Principal:
    if creds is None or creds.scheme.lower() != "bearer":
        raise unauthorized()
    try:
        p = decode_access_token(svc.settings, creds.credentials)
    except (jwt.PyJWTError, ValueError) as exc:
        raise unauthorized("invalid or expired token") from exc
    if p.typ == "shopper":
        # Device binding: access token is only valid from the device it was issued to.
        dev = request.headers.get("X-Device-Id", "")
        expected = svc.hasher.device(p.retailer_id, dev).hex() if dev else ""
        if not p.device or not hmac.compare_digest(expected, p.device):
            raise unauthorized("device mismatch")
    return p


async def require_shopper(p: Principal = Depends(get_principal)) -> Principal:
    if p.typ != "shopper":
        raise forbidden("shopper account required")
    return p


def require_staff(minimum: StaffRole = "staff") -> Callable[..., Awaitable[Principal]]:
    async def _dep(p: Principal = Depends(get_principal)) -> Principal:
        if not p.is_staff or not p.has_role(minimum):
            raise forbidden()
        return p

    return _dep


async def tenant_db(
    p: Principal = Depends(get_principal), svc: Services = Depends(get_services)
) -> AsyncIterator[asyncpg.Connection]:
    async with tenant_tx(svc.pool, p.retailer_id) as conn:
        yield conn


def ensure_branch_access(p: Principal, branch_id: UUID) -> None:
    if p.is_staff and not p.can_access_branch(branch_id):
        raise forbidden("no access to this branch")
