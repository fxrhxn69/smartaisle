"""Password hashing, TOTP and JWT access tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time
import uuid
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import Settings

SubjectType = Literal["shopper", "staff", "kiosk"]
StaffRole = Literal["retailer_admin", "manager", "staff"]
ROLE_RANK: dict[str, int] = {"staff": 1, "manager": 2, "retailer_admin": 3}

_ph = PasswordHasher()
# Used to equalise timing when the account does not exist.
_DUMMY_HASH = _ph.hash("dummy-password-for-timing-equalisation")


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(stored_hash: str | None, password: str) -> bool:
    try:
        return _ph.verify(stored_hash or _DUMMY_HASH, password) and stored_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def totp_now(secret_b32: str, at: float | None = None, step: int = 30, digits: int = 6) -> str:
    key = base64.b32decode(secret_b32.upper() + "=" * (-len(secret_b32) % 8))
    counter = int((at if at is not None else time.time()) // step)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[off : off + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code).zfill(digits)


def verify_totp(secret_b32: str, code: str, window: int = 1) -> bool:
    now = time.time()
    return any(
        hmac.compare_digest(totp_now(secret_b32, now + i * 30), code) for i in range(-window, window + 1)
    )


@dataclass(frozen=True)
class Principal:
    sub: UUID
    retailer_id: UUID
    typ: SubjectType
    role: StaffRole | None = None
    branches: tuple[UUID, ...] = field(default_factory=tuple)
    device: str | None = None  # hex HMAC of device id (shoppers)
    jti: str = ""

    @property
    def is_staff(self) -> bool:
        return self.typ == "staff"

    def has_role(self, minimum: StaffRole) -> bool:
        return self.role is not None and ROLE_RANK[self.role] >= ROLE_RANK[minimum]

    def can_access_branch(self, branch_id: UUID) -> bool:
        return not self.branches or branch_id in self.branches


def issue_access_token(settings: Settings, p: Principal) -> str:
    now = int(time.time())
    claims: dict[str, object] = {
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "sub": str(p.sub),
        "rid": str(p.retailer_id),
        "typ": p.typ,
        "iat": now,
        "nbf": now,
        "exp": now + settings.access_ttl_s,
        "jti": uuid.uuid4().hex,
    }
    if p.role:
        claims["role"] = p.role
    if p.branches:
        claims["br"] = [str(b) for b in p.branches]
    if p.device:
        claims["dev"] = p.device
    return jwt.encode(claims, settings.jwt_secret.get_secret_value(), algorithm="HS256")


def decode_access_token(settings: Settings, token: str) -> Principal:
    """Raises jwt.PyJWTError on any problem."""
    c = jwt.decode(
        token,
        settings.jwt_secret.get_secret_value(),
        algorithms=["HS256"],
        audience=settings.jwt_audience,
        issuer=settings.jwt_issuer,
        leeway=10,
        options={"require": ["exp", "iat", "sub", "aud", "iss"]},
    )
    typ = c.get("typ")
    if typ not in ("shopper", "staff", "kiosk"):
        raise jwt.InvalidTokenError("bad typ")
    role = c.get("role")
    if typ == "staff" and role not in ROLE_RANK:
        raise jwt.InvalidTokenError("bad role")
    return Principal(
        sub=UUID(c["sub"]),
        retailer_id=UUID(c["rid"]),
        typ=typ,
        role=role,
        branches=tuple(UUID(b) for b in c.get("br", [])),
        device=c.get("dev"),
        jti=c.get("jti", ""),
    )
