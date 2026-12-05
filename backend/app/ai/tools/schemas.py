"""Server-side validation of tool inputs. `strict: true` guarantees schema shape, but bounds (lengths,
ranges, counts) cannot be expressed there, so every call is validated here before execution."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Department = Literal["any", "grocery", "fresh", "household", "personal_care", "baby", "electronics",
                     "hardware", "toys_gifts", "stationery", "pet"]
AllergenCode = Literal["peanut", "tree_nut", "milk", "egg", "gluten", "soy", "fish", "shellfish", "sesame",
                       "mustard"]
DietTag = Literal["vegetarian", "vegan", "halal", "gluten_free", "diabetic_friendly", "low_sugar"]

_DEFS = Path(__file__).with_name("definitions.json")


@lru_cache
def tool_definitions() -> list[dict[str, Any]]:
    """Tool list exactly as sent to the API. Order and bytes stay stable (prompt-cache prefix)."""
    data = json.loads(_DEFS.read_text(encoding="utf-8"))
    tools: list[dict[str, Any]] = data["tools"]
    return tools


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchIn(_In):
    query: str = Field(min_length=1, max_length=200)
    department: Department
    max_unit_price: float | None = Field(default=None, ge=0, le=10_000_000)
    brand_tier: Literal["any", "value", "mainstream", "premium"]
    include_out_of_stock: bool
    limit: int = Field(ge=1, le=20)


class CheckStockIn(_In):
    product_ids: list[str] = Field(min_length=1, max_length=20)


class SubstitutesIn(_In):
    product_id: str
    purpose: Literal["cheaper", "out_of_stock", "dietary", "similar"]
    limit: int = Field(ge=1, le=5)


class HouseholdIn(_In):
    pass


class ConstraintsIn(_In):
    allergens: list[AllergenCode] = Field(max_length=10)
    diet_tags: list[DietTag] = Field(max_length=6)
    avoid_terms: list[str] = Field(max_length=10)


class EstimateItem(_In):
    product_id: str
    days: int = Field(ge=1, le=31)
    adults: int | None = Field(default=None, ge=0, le=30)
    children: int | None = Field(default=None, ge=0, le=30)


class EstimateIn(_In):
    items: list[EstimateItem] = Field(min_length=1, max_length=40)


class FollowupIn(_In):
    field: Literal["household_size", "days", "diet", "allergies", "budget", "use_case", "recipient_age",
                   "brand_preference", "size_or_spec", "other"]
    question: str = Field(min_length=1, max_length=300)
    options: list[str] = Field(max_length=6)
    allow_free_text: bool


class Requirement(_In):
    need: str = Field(max_length=300)
    days: int | None = Field(default=None, ge=1, le=365)
    household_size: int | None = Field(default=None, ge=1, le=30)
    budget: float | None = Field(default=None, ge=0, le=10_000_000)
    diet_tags: list[str] = Field(max_length=10)
    use_case: str | None = Field(default=None, max_length=200)


class ProposedItem(_In):
    product_id: str
    quantity: float = Field(gt=0, le=100)
    why: str = Field(max_length=400)
    substitute_ids: list[str] = Field(max_length=3)


class UnmetNeed(_In):
    need: str = Field(min_length=1, max_length=200)
    reason: Literal["no_match", "out_of_stock", "restricted", "over_budget"]


class ProposeIn(_In):
    summary: str = Field(max_length=800)
    requirement: Requirement
    items: list[ProposedItem] = Field(max_length=40)
    unmet_needs: list[UnmetNeed] = Field(max_length=10)


class AddItem(_In):
    product_id: str
    quantity: float = Field(gt=0, le=100)
    why: str = Field(max_length=400)


class AddIn(_In):
    items: list[AddItem] = Field(min_length=1, max_length=50)


INPUT_MODELS: dict[str, type[_In]] = {
    "search_products": SearchIn,
    "check_stock": CheckStockIn,
    "get_substitutes": SubstitutesIn,
    "get_household_profile": HouseholdIn,
    "set_session_constraints": ConstraintsIn,
    "estimate_quantity": EstimateIn,
    "ask_followup": FollowupIn,
    "propose_list": ProposeIn,
    "add_to_list": AddIn,
}
