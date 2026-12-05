"""Database access. Every tenant query runs inside `tenant_tx`, which sets the RLS tenant GUC
for the duration of ONE transaction (`set_config(..., is_local => true)`), so pooled connections
never leak tenant context between requests."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import asyncpg


async def _init_connection(conn: asyncpg.Connection) -> None:
    for typ in ("json", "jsonb"):
        await conn.set_type_codec(typ, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(dsn: str, min_size: int = 1, max_size: int = 10) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(dsn, min_size=min_size, max_size=max_size, init=_init_connection)
    assert pool is not None
    return pool


@asynccontextmanager
async def tenant_tx(pool: asyncpg.Pool, retailer_id: UUID) -> AsyncIterator[asyncpg.Connection]:
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.retailer_id', $1, true)", str(retailer_id))
        yield conn


@asynccontextmanager
async def anon_tx(pool: asyncpg.Pool) -> AsyncIterator[asyncpg.Connection]:
    """Transaction with NO tenant context: RLS hides every tenant row. Used for pre-auth lookups
    through SECURITY DEFINER functions only."""
    async with pool.acquire() as conn, conn.transaction():
        yield conn


def record_to_dict(rec: asyncpg.Record | None) -> dict[str, Any] | None:
    return dict(rec) if rec is not None else None
