from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis

from app.adapters.pos_mock_csv import MockCsvPosAdapter
from app.adapters.sms_console import ConsoleSms
from app.ai.embeddings import get_embedder
from app.ai.llm import AnthropicLlm, LlmClient
from app.core.config import Settings, get_settings
from app.core.crypto import FieldCipher, Hasher
from app.core.db import create_pool
from app.core.deps import Services
from app.core.errors import install_error_handlers
from app.core.logging import configure_logging
from app.core.ratelimit import RateLimiter
from app.modules.admin.router import router as admin_router
from app.modules.assistant.router import router as assistant_router
from app.modules.auth.router import router as auth_router
from app.modules.catalogue.router import router as catalogue_router
from app.modules.households.router import router as households_router
from app.modules.inventory.router import router as inventory_router
from app.modules.lists.router import router as lists_router
from app.modules.me.router import router as me_router
from app.modules.orders.router import admin_router as admin_orders_router
from app.modules.orders.router import router as orders_router
from app.modules.tenant.router import router as tenant_router


async def build_services(settings: Settings, redis: Redis | None = None) -> Services:
    pool = await create_pool(settings.database_url, settings.db_pool_min, settings.db_pool_max)
    r = redis or Redis.from_url(settings.redis_url, decode_responses=False)
    return Services(
        settings=settings,
        pool=pool,
        redis=r,
        cipher=FieldCipher(settings.field_keys.get_secret_value()),
        hasher=Hasher(settings.hmac_pepper.get_secret_value()),
        limiter=RateLimiter(r),
        sms=ConsoleSms(),
        pos=MockCsvPosAdapter(),
        embedder=get_embedder(settings.embedding_provider, settings.embedding_model_name),
        llm=_build_llm(settings),
    )


def _build_llm(settings: Settings) -> LlmClient | None:
    if settings.ai_provider == "anthropic" and settings.env != "test":
        return AnthropicLlm(settings)
    return None


def create_app(settings: Settings | None = None, services: Services | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owns = services is None
        app.state.services = services or await build_services(settings)
        try:
            yield
        finally:
            if owns:
                await app.state.services.pool.close()
                await app.state.services.redis.aclose()

    if settings.env != "test":
        configure_logging()
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if settings.env == "prod" else "/docs",
        openapi_url=None if settings.env == "prod" else "/openapi.json",
    )
    if services is not None:
        app.state.services = services
    install_error_handlers(app)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "X-Retailer-Slug", "X-Device-Id", "Idempotency-Key"],
        )

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        rid = request.headers.get("X-Request-Id") or uuid.uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-Id"] = rid[:64]
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        if settings.env == "prod":
            response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
        return response

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(request: Request) -> dict[str, str]:
        svc: Services = request.app.state.services
        async with svc.pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        await svc.redis.ping()
        return {"status": "ready"}

    for r in (auth_router, me_router, catalogue_router, inventory_router, admin_router, households_router,
              lists_router, assistant_router, tenant_router, orders_router, admin_orders_router):
        app.include_router(r)
    return app
