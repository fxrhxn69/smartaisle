from __future__ import annotations

import phonenumbers

from app.core.errors import AppError


def normalize_phone(raw: str, default_region: str = "BD") -> str:
    """Return E.164 or raise a 422 AppError. Only mobile-capable numbers can receive OTP."""
    try:
        num = phonenumbers.parse(raw.strip(), default_region)
    except phonenumbers.NumberParseException as exc:
        raise AppError(422, "invalid_phone", "phone number is not valid") from exc
    if not phonenumbers.is_valid_number(num):
        raise AppError(422, "invalid_phone", "phone number is not valid")
    ntype = phonenumbers.number_type(num)
    if ntype not in (phonenumbers.PhoneNumberType.MOBILE, phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE):
        raise AppError(422, "invalid_phone", "a mobile number is required")
    return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)


def mask_phone(last4: str) -> str:
    return f"*******{last4}"
