"""Test infrastructure.

Postgres: SA_TEST_ADMIN_DSN (CI service container) or an embedded server via `pgserver` (local dev).
A fresh database is created per session, migrated, and seeded. The API connects as a NON-privileged
login role so Row-Level Security is genuinely enforced in every API test.
Redis: fakeredis (flushed before each test).
"""

from __future__ import annotations

import base64
import os
import random
import tempfile
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import fakeredis
import httpx
import pytest

from app.adapters.sms_console import ConsoleSms
from app.core.config import Settings
from app.core.db import _init_connection
from app.db.migrate import migrate
from app.main import build_services, create_app
from seed.seed import DEFAULT_STAFF_PASSWORD, seed

APP_USER = "sa_app_test"
APP_PASSWORD = "sa-app-test-password"  # test-only credential


def _with_db(dsn: str, db: str, user: str | None = None, password: str | None = None) -> str:
    u = urlsplit(dsn)
    host = u.hostname or "127.0.0.1"
    port = f":{u.port}" if u.port else ""
    if user is None:
        netloc = u.netloc.rsplit("@", 1)[0] + "@" + host + port if "@" in u.netloc else host + port
    else:
        netloc = f"{user}:{password}@{host}{port}" if password else f"{user}@{host}{port}"
    return urlunsplit((u.scheme, netloc, f"/{db}", u.query, ""))


@pytest.fixture(scope="session")
def admin_base_dsn() -> str:
    env = os.environ.get("SA_TEST_ADMIN_DSN")
    if env:
        return env
    import pgserver  # local fallback

    srv = pgserver.get_server(Path(tempfile.gettempdir()) / "sa_pgtest", cleanup_mode="stop")
    return str(srv.get_uri())


@dataclass
class Db:
    admin_dsn: str
    app_dsn: str
    seed: dict[str, Any]


@pytest.fixture(scope="session")
async def db(admin_base_dsn: str) -> AsyncIterator[Db]:
    name = f"sa_test_{uuid.uuid4().hex[:10]}"
    c = await asyncpg.connect(admin_base_dsn)
    await c.execute(f'CREATE DATABASE "{name}"')
    await c.close()
    admin_dsn = _with_db(admin_base_dsn, name)
    await migrate(admin_dsn, app_user=APP_USER, app_password=APP_PASSWORD)
    summary = await seed(admin_dsn)
    yield Db(admin_dsn=admin_dsn, app_dsn=_with_db(admin_base_dsn, name, APP_USER, APP_PASSWORD),
             seed=summary.retailers)
    c = await asyncpg.connect(admin_base_dsn)
    await c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    await c.close()


@pytest.fixture(scope="session")
def settings(db: Db) -> Settings:
    return Settings(
        env="test",
        database_url=db.app_dsn,
        jwt_secret="test-jwt-secret-" + "x" * 32,
        hmac_pepper="test-pepper-" + "y" * 32,
        field_keys="k1:" + base64.b64encode(b"\x01" * 32).decode(),
        db_pool_max=5,
    )


@pytest.fixture(scope="session")
async def services(settings: Settings) -> AsyncIterator[Any]:
    svc = await build_services(settings, redis=fakeredis.FakeAsyncRedis())
    yield svc
    await svc.pool.close()


@pytest.fixture(autouse=True)
async def _flush_redis(services: Any) -> None:
    await services.redis.flushall()


@pytest.fixture(scope="session")
async def client(settings: Settings, services: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings, services)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def admin_conn(db: Db) -> AsyncIterator[asyncpg.Connection]:
    """Privileged connection (bypasses RLS) for test setup and inspection only."""
    conn = await asyncpg.connect(db.admin_dsn)
    await _init_connection(conn)
    yield conn
    await conn.close()


# ------------------------------------------------------------------ world / helpers
@dataclass
class RetailerWorld:
    slug: str
    id: uuid.UUID
    branches: list[uuid.UUID]          # ordered by code
    staff_branch: uuid.UUID            # branch the seeded 'staff' user is scoped to


@pytest.fixture(scope="session")
async def world(db: Db) -> dict[str, RetailerWorld]:
    conn = await asyncpg.connect(db.admin_dsn)
    out: dict[str, RetailerWorld] = {}
    for slug in ("demo-mart", "city-grocer"):
        rid = await conn.fetchval("SELECT id FROM retailers WHERE slug = $1", slug)
        branches = [r["id"] for r in await conn.fetch(
            "SELECT id FROM branches WHERE retailer_id = $1 ORDER BY code", rid)]
        sb = await conn.fetchval(
            "SELECT branch_ids[1] FROM staff_users WHERE retailer_id = $1 AND role = 'staff'", rid)
        out[slug] = RetailerWorld(slug=slug, id=rid, branches=branches, staff_branch=sb)
    await conn.close()
    return out


def new_phone() -> str:
    return f"+88017{random.randint(10_000_000, 99_999_999)}"


def new_device() -> str:
    return "dev_" + uuid.uuid4().hex


@dataclass
class ShopperSession:
    slug: str
    phone: str
    device: str
    access: str
    refresh: str
    shopper_id: uuid.UUID

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.access}", "X-Device-Id": self.device}


async def request_code(client: httpx.AsyncClient, sms: ConsoleSms, slug: str, phone: str, device: str) -> str:
    r = await client.post("/v1/auth/otp/request", json={"phone": phone, "device_id": device},
                          headers={"X-Retailer-Slug": slug})
    assert r.status_code == 202, r.text
    msg = sms.last_to(phone)
    assert msg is not None
    return msg.split("code is ")[1][:6]


async def login_shopper(
    client: httpx.AsyncClient, services: Any, slug: str = "demo-mart", phone: str | None = None,
    device: str | None = None,
) -> ShopperSession:
    phone = phone or new_phone()
    device = device or new_device()
    code = await request_code(client, services.sms, slug, phone, device)
    r = await client.post("/v1/auth/otp/verify", json={"phone": phone, "code": code, "device_id": device},
                          headers={"X-Retailer-Slug": slug})
    assert r.status_code == 200, r.text
    body = r.json()
    return ShopperSession(slug, phone, device, body["access_token"], body["refresh_token"],
                          uuid.UUID(body["shopper_id"]))


async def login_staff(client: httpx.AsyncClient, slug: str, role: str) -> dict[str, str]:
    local = {"retailer_admin": "admin"}.get(role, role)
    r = await client.post("/v1/auth/staff/login", json={
        "retailer_slug": slug, "email": f"{local}@{slug}.example", "password": DEFAULT_STAFF_PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def product_id(conn: asyncpg.Connection, rid: uuid.UUID, name_like: str) -> uuid.UUID:
    pid = await conn.fetchval(
        "SELECT id FROM products WHERE retailer_id = $1 AND name_en ILIKE $2 ORDER BY name_en LIMIT 1",
        rid, name_like,
    )
    assert pid is not None, name_like
    return pid  # type: ignore[no-any-return]
