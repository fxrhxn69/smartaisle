from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

DeviceId = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_\-]+$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class OtpRequestIn(_Strict):
    phone: str = Field(min_length=6, max_length=20)
    device_id: str = DeviceId


class OtpRequestOut(BaseModel):
    status: Literal["sent"] = "sent"
    expires_in: int
    resend_after: int


class OtpVerifyIn(_Strict):
    phone: str = Field(min_length=6, max_length=20)
    code: str = Field(pattern=r"^\d{4,8}$")
    device_id: str = DeviceId
    platform: Literal["android", "ios", "web"] = "android"


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - OAuth token type literal, not a secret
    expires_in: int


class ShopperLoginOut(TokenPair):
    shopper_id: UUID
    is_new: bool


class RefreshIn(_Strict):
    refresh_token: str = Field(min_length=40, max_length=200)
    device_id: str | None = Field(default=None, min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_\-]+$")


class LogoutIn(_Strict):
    refresh_token: str = Field(min_length=40, max_length=200)


class StaffLoginIn(_Strict):
    retailer_slug: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9-]+$")
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=1, max_length=256)
    totp_code: str | None = Field(default=None, pattern=r"^\d{6}$")


class StaffLoginOut(TokenPair):
    staff_id: UUID
    role: str
    mfa_enrolled: bool
