"""Output guards on the model's free text. Prices in text must be amounts that a tool actually returned
in this session (or that the shopper stated, e.g. a budget); anything else is redacted, never shown."""

from __future__ import annotations

import re

_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
_NUM = r"[0-9০-৯][0-9০-৯,]*(?:\.[0-9০-৯]+)?"
_CUR = r"(?:৳|tk\.?|bdt|taka|টাকা|টাকার)"
PRICE_RE = re.compile(rf"(?i)(?:{_CUR}\s*(?P<a>{_NUM})|(?P<b>{_NUM})\s*(?:/-\s*)?{_CUR})")
_ANY_NUM = re.compile(_NUM)

REDACTED = {"en": "[price shown in your list]", "bn": "[দাম তালিকায় দেখুন]"}


def to_number(s: str) -> float | None:
    try:
        return float(s.translate(_BN_DIGITS).replace(",", ""))
    except ValueError:
        return None


def numbers_in(text: str) -> set[float]:
    out = set()
    for m in _ANY_NUM.findall(text):
        v = to_number(m)
        if v is not None:
            out.add(v)
    return out


def guard_prices(text: str, allowed: set[float], locale: str) -> tuple[str, int]:
    """Replace unverified currency amounts. Returns (text, number_of_redactions)."""
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        v = to_number(m.group("a") or m.group("b"))
        if v is not None and any(abs(v - a) <= 0.5 for a in allowed):
            return m.group(0)
        count += 1
        return REDACTED.get(locale, REDACTED["en"])

    return PRICE_RE.sub(repl, text), count
