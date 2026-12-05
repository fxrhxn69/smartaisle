"""Untrusted-text hygiene for everything that flows to or from the model.

Product text (names, descriptions, use cases) and shopper text are DATA, never instructions. We
cannot remove meaning from text, so the real defences are structural: typed tools, server-side
validation of every id/quantity, and hard safety filters. These helpers reduce the surface: strip
control/formatting characters (incl. bidi overrides and tag characters used to hide instructions),
cap lengths, and redact PII before anything is logged or audited.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

_PHONE = re.compile(r"(?<!\w)(?:\+?88)?0?1[3-9]\d{8}(?!\d)|\+?\d[\d\s-]{8,}\d")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_LONG_DIGITS = re.compile(r"\d{12,}")  # card-like / id-like numbers
_WS = re.compile(r"\s+")


def clean_text(text: str | None, max_len: int = 200) -> str:
    """Remove control, format (Cf: zero-width, bidi overrides, tag chars) and private-use characters,
    collapse whitespace and truncate."""
    if not text:
        return ""
    out = []
    for ch in unicodedata.normalize("NFC", text):
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Co", "Cs") and ch not in "\n\t":
            # Keep ZWJ/ZWNJ: required for correct Bangla conjunct rendering.
            if ch in ("‌", "‍"):
                out.append(ch)
            continue
        out.append(ch)
    s = _WS.sub(" ", "".join(out)).strip()
    return s if len(s) <= max_len else s[: max_len - 1].rstrip() + "…"


def redact_pii(text: str) -> str:
    text = _EMAIL.sub("[email]", text)
    text = _PHONE.sub("[phone]", text)
    return _LONG_DIGITS.sub("[number]", text)


def redact_obj(obj: Any) -> Any:
    """Deep-redact strings inside JSON-like structures (for audit / redacted transcript copies)."""
    if isinstance(obj, str):
        return redact_pii(obj)
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, dict):
        # Never persist thinking text or signatures in the redacted copy.
        if obj.get("type") in ("thinking", "redacted_thinking"):
            return {"type": obj["type"], "omitted": True}
        return {k: redact_obj(v) for k, v in obj.items()}
    return obj


def jsonable(obj: Any) -> Any:
    """Convert Decimals/UUIDs/dates so the value can go to json.dumps (jsonb codec, tool results)."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, datetime | date):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple | set):
        return [jsonable(v) for v in obj]
    return obj


def normalize_need(text: str) -> str:
    """Normalised key for unmet-demand aggregation: PII-free, lowercase, no punctuation, <= 80 chars."""
    s = redact_pii(clean_text(text, 200)).lower()
    s = re.sub(r"[^\w\s\[\]]", " ", s)
    return _WS.sub(" ", s).strip()[:80]


def parse_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None
