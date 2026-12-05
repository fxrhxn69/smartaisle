"""Minimal, transparent SQL migration runner.

Runs backend/migrations/NNNN_*.sql in order with a privileged role (owner / BYPASSRLS), records
applied versions with a checksum, and optionally ensures the runtime login role exists as a member of
the non-privileged `smartaisle_app` role.

    python -m app.db.migrate --dsn postgresql://postgres:...@db/smartaisle \
        --app-user sa_app --app-password-env SA_APP_DB_PASSWORD
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
from pathlib import Path

import asyncpg

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


async def migrate(
    dsn: str,
    migrations_dir: Path = MIGRATIONS_DIR,
    app_user: str | None = None,
    app_password: str | None = None,
) -> list[str]:
    conn = await asyncpg.connect(dsn)
    applied_now: list[str] = []
    try:
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                 version text PRIMARY KEY, checksum text NOT NULL,
                 applied_at timestamptz NOT NULL DEFAULT now())"""
        )
        done = {r["version"]: r["checksum"] for r in await conn.fetch("SELECT * FROM schema_migrations")}
        for path in sorted(migrations_dir.glob("[0-9][0-9][0-9][0-9]_*.sql")):  # noqa: ASYNC240 - CLI-only migration runner, files are tiny
            sql = path.read_text(encoding="utf-8")
            # Line-ending independent, so Windows and Linux checkouts agree.
            checksum = hashlib.sha256(sql.replace("\r\n", "\n").encode()).hexdigest()
            version = path.stem
            if version in done:
                if done[version] != checksum:
                    raise RuntimeError(f"migration {version} was modified after being applied")
                continue
            await conn.execute(sql)  # each file manages its own BEGIN/COMMIT
            await conn.execute(
                "INSERT INTO schema_migrations (version, checksum) VALUES ($1, $2)", version, checksum
            )
            applied_now.append(version)
        await conn.execute("REVOKE ALL ON schema_migrations FROM smartaisle_app")
        if app_user:
            if not _IDENT.match(app_user):
                raise ValueError("invalid app user name")
            exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", app_user)
            if not exists:
                await conn.execute(f'CREATE ROLE "{app_user}" LOGIN NOBYPASSRLS IN ROLE smartaisle_app')
            if app_password:
                # Role names cannot be parameterised; password is passed as a literal via quote_literal.
                lit = await conn.fetchval("SELECT quote_literal($1)", app_password)
                await conn.execute(f'ALTER ROLE "{app_user}" PASSWORD {lit}')
    finally:
        await conn.close()
    return applied_now


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=os.environ.get("SA_MIGRATE_DATABASE_URL"))
    ap.add_argument("--app-user", default=os.environ.get("SA_APP_DB_USER"))
    ap.add_argument("--app-password-env", default="SA_APP_DB_PASSWORD")
    args = ap.parse_args()
    if not args.dsn:
        raise SystemExit("--dsn or SA_MIGRATE_DATABASE_URL required")
    applied = asyncio.run(
        migrate(args.dsn, app_user=args.app_user, app_password=os.environ.get(args.app_password_env))
    )
    print(f"applied: {applied or 'nothing (up to date)'}")


if __name__ == "__main__":
    main()
