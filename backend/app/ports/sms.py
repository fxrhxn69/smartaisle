from __future__ import annotations

from typing import Protocol


class SmsProvider(Protocol):
    """Pluggable SMS gateway. Implementations must not log message bodies (they contain OTPs)."""

    async def send(self, to_e164: str, message: str) -> None: ...
