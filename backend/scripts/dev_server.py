"""Run the API locally WITHOUT Docker (dev only).

- Embedded PostgreSQL 16 + pgvector via `pgserver`, data kept in backend/.localdb/
- Migrations + demo seed applied on first start
- In-memory Redis (fakeredis): rate limits reset on restart
- Dev secrets generated once into backend/.localdb/dev-secrets.json (git-ignored)

    pip install -e ".[dev,localdb]"
    python scripts/dev_server.py            # http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import fakeredis  # noqa: E402
import pgserver  # noqa: E402
import uvicorn  # noqa: E402

from app.core.config import Settings  # noqa: E402
from app.db.migrate import migrate  # noqa: E402
from app.main import build_services, create_app  # noqa: E402
from seed.seed import seed  # noqa: E402

LOCAL = ROOT / ".localdb"
APP_USER, APP_PASSWORD = "sa_app_dev", "sa-app-dev-local"  # local trust-auth cluster only


def dev_secrets() -> dict[str, str]:
    path = LOCAL / "dev-secrets.json"
    if path.exists():
        return dict(json.loads(path.read_text()))
    data = {
        "jwt_secret": secrets.token_urlsafe(48),
        "hmac_pepper": secrets.token_urlsafe(48),
        "field_keys": "k1:" + base64.b64encode(os.urandom(32)).decode(),
    }
    path.write_text(json.dumps(data))
    return data


async def prepare(base_dsn: str) -> str:
    import asyncpg

    conn = await asyncpg.connect(base_dsn)
    if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = 'smartaisle'"):
        await conn.execute("CREATE DATABASE smartaisle")
    await conn.close()
    admin = base_dsn.rsplit("/", 1)[0] + "/smartaisle"
    applied = await migrate(admin, app_user=APP_USER, app_password=APP_PASSWORD)
    print("migrations applied:", applied or "none (up to date)")
    summary = await seed(admin)
    for slug, info in summary.retailers.items():
        print(" ", slug, {k: v for k, v in info.items() if k != "departments"})
    host_part = admin.split("@", 1)[1]
    return f"postgresql://{APP_USER}:{APP_PASSWORD}@{host_part}"


def main() -> None:
    LOCAL.mkdir(exist_ok=True)
    srv = pgserver.get_server(LOCAL / "pg", cleanup_mode="stop")
    app_dsn = asyncio.run(prepare(srv.get_uri()))
    s = dev_secrets()
    settings = Settings(env="dev", database_url=app_dsn, jwt_secret=s["jwt_secret"],
                        hmac_pepper=s["hmac_pepper"], field_keys=s["field_keys"],
                        cors_origins=["http://localhost:5173", "http://localhost:5300"])

    async def serve() -> None:
        services = await build_services(settings, redis=fakeredis.FakeAsyncRedis())
        app = create_app(settings, services)
        print("OTP codes are printed below (console SMS provider).")
        _orig = services.sms.send

        async def send_and_print(to: str, msg: str) -> None:
            await _orig(to, msg)
            print(f"[dev sms] to ****{to[-4:]}: {msg}")

        services.sms.send = send_and_print  # type: ignore[method-assign]
        port = int(os.environ.get("PORT", "8000"))
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="info")
        await uvicorn.Server(config).serve()

    asyncio.run(serve())


if __name__ == "__main__":
    main()
