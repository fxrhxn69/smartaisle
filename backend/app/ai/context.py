"""Per-session AI context. Identity (retailer, branch, shopper, household) comes from the authenticated
session row, NEVER from model output, so the model cannot address another shopper's data."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import asyncpg

# Diet tags enforced as HARD filters in food departments; others (diabetic_friendly, low_sugar...)
# are soft ranking preferences.
HARD_DIET_TAGS = frozenset({"vegetarian", "vegan", "halal", "gluten_free"})
FOOD_DEPARTMENTS = ["grocery", "fresh", "baby", "pet"]   # unverified allergen info = unsafe here
# Diet filters apply to human food only: departments or category paths (diapers are not "halal").
DIET_SCOPES = ["grocery", "fresh", "baby/feeding"]


@dataclass
class AiContext:
    retailer_id: UUID
    branch_id: UUID
    session_id: UUID | None = None
    channel: str = "app"
    locale: str = "bn"
    shopper_id: UUID | None = None
    staff_user_id: UUID | None = None
    household_id: UUID | None = None
    allergens: list[str] = field(default_factory=list)
    diet_hard: list[str] = field(default_factory=list)
    diet_soft: list[str] = field(default_factory=list)
    avoid_terms: list[str] = field(default_factory=list)
    age_verified: bool = False
    personalization: bool = False

    def safety_params(self) -> tuple[Any, ...]:
        """Positional params $3..$8 shared by every AI product query (see search._BASE)."""
        avoid = [f"%{_escape_like(t)}%" for t in self.avoid_terms if t.strip()]
        return (self.allergens, FOOD_DEPARTMENTS, self.age_verified, self.diet_hard, DIET_SCOPES, avoid)


def _escape_like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def split_diet(tags: list[str]) -> tuple[list[str], list[str]]:
    hard = sorted({t for t in tags if t in HARD_DIET_TAGS})
    soft = sorted({t for t in tags if t not in HARD_DIET_TAGS})
    return hard, soft


async def personalization_granted(conn: asyncpg.Connection, rid: UUID, shopper_id: UUID) -> bool:
    v = await conn.fetchval(
        """SELECT granted FROM consents WHERE retailer_id = $1 AND shopper_id = $2
             AND consent = 'personalization' ORDER BY created_at DESC, id LIMIT 1""",
        rid, shopper_id,
    )
    return bool(v)


async def primary_household(conn: asyncpg.Connection, rid: UUID, shopper_id: UUID) -> UUID | None:
    hid: UUID | None = await conn.fetchval(
        """SELECT household_id FROM household_members WHERE retailer_id = $1 AND shopper_id = $2
           ORDER BY joined_at, household_id LIMIT 1""",
        rid, shopper_id,
    )
    return hid


async def load_context(conn: asyncpg.Connection, session: asyncpg.Record | dict[str, Any]) -> AiContext:
    s = dict(session)
    ctx = AiContext(
        retailer_id=s["retailer_id"], branch_id=s["branch_id"], session_id=s["id"], channel=s["channel"],
        locale=s["locale"], shopper_id=s.get("shopper_id"), staff_user_id=s.get("staff_user_id"),
        household_id=s.get("household_id"),
    )
    if ctx.shopper_id is not None:
        row = await conn.fetchrow(
            """SELECT s.age_verified_at IS NOT NULL AS age_ok,
                      coalesce((SELECT array_agg(DISTINCT a ORDER BY a)
                                FROM household_members m
                                JOIN household_profiles hp
                                  ON hp.retailer_id = m.retailer_id AND hp.household_id = m.household_id
                                CROSS JOIN LATERAL unnest(hp.allergens) a
                                WHERE m.retailer_id = s.retailer_id AND m.shopper_id = s.id), '{}') AS allergens
               FROM shoppers s WHERE s.retailer_id = $1 AND s.id = $2 AND s.status = 'active'""",
            ctx.retailer_id, ctx.shopper_id,
        )
        if row is not None:
            ctx.allergens = list(row["allergens"])
            ctx.age_verified = bool(row["age_ok"])
        ctx.personalization = await personalization_granted(conn, ctx.retailer_id, ctx.shopper_id)
        if ctx.household_id is not None:
            prof = await conn.fetchrow(
                "SELECT diet_tags, avoid_terms FROM household_profiles WHERE retailer_id = $1 AND household_id = $2",
                ctx.retailer_id, ctx.household_id,
            )
            if prof is not None:
                ctx.diet_hard, ctx.diet_soft = split_diet(list(prof["diet_tags"]))
                ctx.avoid_terms = list(prof["avoid_terms"])
    else:
        ctx.age_verified = bool((s.get("constraints") or {}).get("age_verified", False))
    # Session constraints (entered by staff, or stated by the shopper mid-conversation via
    # set_session_constraints) can only ADD restrictions on top of the profile, never remove them.
    c = s.get("constraints") or {}
    ctx.allergens = sorted(set(ctx.allergens) | set(c.get("allergens") or []))
    hard, soft = split_diet(list(c.get("diet_tags") or []))
    ctx.diet_hard = sorted(set(ctx.diet_hard) | set(hard))
    ctx.diet_soft = sorted(set(ctx.diet_soft) | set(soft))
    ctx.avoid_terms = sorted(set(ctx.avoid_terms) | set(c.get("avoid_terms") or []))
    return ctx
