from __future__ import annotations

from typing import Any
from uuid import UUID

import asyncpg

from app.core.security import Principal


async def write_audit(
    conn: asyncpg.Connection,
    *,
    retailer_id: UUID,
    actor_type: str,
    actor_id: UUID | None,
    action: str,
    entity_type: str | None = None,
    entity_id: UUID | None = None,
    reason: str | None = None,
    metadata: dict[str, Any] | None = None,
    ip_hash: bytes | None = None,
) -> None:
    await conn.execute(
        """INSERT INTO audit_logs (retailer_id, actor_type, actor_id, action, entity_type, entity_id,
                                   reason, metadata, ip_hash)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)""",
        retailer_id, actor_type, actor_id, action, entity_type, entity_id, reason, metadata or {}, ip_hash,
    )


async def audit_principal(
    conn: asyncpg.Connection, p: Principal, action: str, **kw: Any
) -> None:
    await write_audit(conn, retailer_id=p.retailer_id, actor_type=p.typ, actor_id=p.sub, action=action, **kw)
