"""Household profile (size, allergens, diet). Allergens are SAFETY data: they are hard filters for
every AI suggestion and are never used for marketing."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.ai.sanitize import clean_text
from app.core.audit import audit_principal
from app.core.deps import require_shopper, tenant_db
from app.core.errors import AppError, forbidden
from app.core.security import Principal

router = APIRouter(prefix="/v1/households", tags=["households"])

DietTag = Literal["vegetarian", "vegan", "halal", "gluten_free", "diabetic_friendly", "low_sugar"]


class ProfileIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    adults: int = Field(ge=0, le=30)
    children: int = Field(default=0, ge=0, le=30)
    child_ages: list[int] = Field(default=[], max_length=30)
    allergens: list[str] = Field(default=[], max_length=20)
    diet_tags: list[DietTag] = Field(default=[], max_length=10)
    avoid_terms: list[str] = Field(default=[], max_length=20)
    weekly_budget: Decimal | None = Field(default=None, ge=0, le=10_000_000)

    @field_validator("child_ages")
    @classmethod
    def _ages(cls, v: list[int]) -> list[int]:
        if any(a < 0 or a > 17 for a in v):
            raise ValueError("child ages must be 0-17")
        return v

    @field_validator("avoid_terms")
    @classmethod
    def _terms(cls, v: list[str]) -> list[str]:
        return sorted({clean_text(t, 40).lower() for t in v if clean_text(t, 40)})


class HouseholdOut(BaseModel):
    household_id: UUID | None
    role: str | None = None
    adults: int | None = None
    children: int | None = None
    child_ages: list[int] = []
    allergens: list[str] = []
    diet_tags: list[str] = []
    avoid_terms: list[str] = []
    weekly_budget: Decimal | None = None


async def _load(conn: asyncpg.Connection, p: Principal) -> HouseholdOut:
    row = await conn.fetchrow(
        """SELECT m.household_id, m.role::text AS role, hp.adults, hp.children, hp.child_ages, hp.allergens,
                  hp.diet_tags, hp.avoid_terms, hp.weekly_budget
           FROM household_members m
           LEFT JOIN household_profiles hp ON hp.retailer_id = m.retailer_id AND hp.household_id = m.household_id
           WHERE m.retailer_id = $1 AND m.shopper_id = $2 ORDER BY m.joined_at, m.household_id LIMIT 1""",
        p.retailer_id, p.sub,
    )
    if row is None:
        return HouseholdOut(household_id=None)
    d: dict[str, Any] = dict(row)
    for k in ("child_ages", "allergens", "diet_tags", "avoid_terms"):
        d[k] = list(d[k] or [])
    return HouseholdOut(**d)


@router.get("/me", response_model=HouseholdOut)
async def get_household(
    p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db)
) -> HouseholdOut:
    return await _load(conn, p)


@router.put("/me/profile", response_model=HouseholdOut)
async def put_profile(
    body: ProfileIn, p: Principal = Depends(require_shopper), conn: asyncpg.Connection = Depends(tenant_db)
) -> HouseholdOut:
    known = {r["code"] for r in await conn.fetch("SELECT code FROM allergens")}
    unknown = sorted(set(body.allergens) - known)
    if unknown:
        raise AppError(422, "unknown_allergen", f"unknown allergen codes: {', '.join(unknown[:5])}")
    current = await _load(conn, p)
    hid = current.household_id
    if hid is None:
        hid = await conn.fetchval(
            "INSERT INTO households (retailer_id, owner_shopper_id) VALUES ($1, $2) RETURNING id",
            p.retailer_id, p.sub,
        )
        await conn.execute(
            "INSERT INTO household_members (retailer_id, household_id, shopper_id, role) VALUES ($1, $2, $3, 'owner')",
            p.retailer_id, hid, p.sub,
        )
    elif current.role == "viewer":
        raise forbidden("viewers cannot edit the household profile")
    await conn.execute(
        """INSERT INTO household_profiles (retailer_id, household_id, adults, children, child_ages, allergens,
                                           diet_tags, avoid_terms, weekly_budget, updated_by, updated_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, now())
           ON CONFLICT (retailer_id, household_id) DO UPDATE SET
             adults = EXCLUDED.adults, children = EXCLUDED.children, child_ages = EXCLUDED.child_ages,
             allergens = EXCLUDED.allergens, diet_tags = EXCLUDED.diet_tags, avoid_terms = EXCLUDED.avoid_terms,
             weekly_budget = EXCLUDED.weekly_budget, updated_by = EXCLUDED.updated_by, updated_at = now()""",
        p.retailer_id, hid, body.adults, body.children, body.child_ages, sorted(set(body.allergens)),
        sorted(set(body.diet_tags)), body.avoid_terms, body.weekly_budget, p.sub,
    )
    # Audit WHAT changed category-wise, never the health data itself.
    await audit_principal(conn, p, "household.profile.update", entity_type="household", entity_id=hid,
                          metadata={"allergens_changed": sorted(set(body.allergens)) != current.allergens})
    return await _load(conn, p)
