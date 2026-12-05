"""Public white-label configuration (pre-auth): what the app needs to brand itself and render forms."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header

from app.core.db import anon_tx
from app.core.deps import Services, get_services
from app.core.errors import AppError

router = APIRouter(prefix="/v1", tags=["tenant"])

DIET_TAGS = ["vegetarian", "vegan", "halal", "gluten_free", "diabetic_friendly", "low_sugar"]


@router.get("/tenant")
async def tenant_config(
    svc: Services = Depends(get_services), x_retailer_slug: str = Header(..., alias="X-Retailer-Slug"),
) -> dict[str, Any]:
    slug = x_retailer_slug.strip().lower()
    if not slug or len(slug) > 64:
        raise AppError(404, "unknown_retailer", "retailer not found")
    async with anon_tx(svc.pool) as conn:
        row = await conn.fetchrow("SELECT * FROM tenant_public($1)", slug)
        allergens = await conn.fetch("SELECT code, name_en, name_bn FROM allergens ORDER BY code")
    if row is None or row["status"] != "active":
        raise AppError(404, "unknown_retailer", "retailer not found")
    branding = row["branding"] or {}
    return {
        "slug": row["slug"], "name": row["name"], "currency": row["currency"].strip(),
        "default_locale": row["default_locale"], "ai_enabled": row["ai_enabled"],
        "delivery_fee": float(row["delivery_fee"]),
        "branding": {"app_name": branding.get("app_name", row["name"]),
                     "primary_color": branding.get("primary_color", "#0B7A4B"),
                     "logo_url": branding.get("logo_url")},
        "allergens": [dict(a) for a in allergens], "diet_tags": DIET_TAGS,
    }
