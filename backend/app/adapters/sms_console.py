from __future__ import annotations

import logging
from collections import deque

log = logging.getLogger("sms.console")


class ConsoleSms:
    """Dev/test SMS provider. Keeps an in-memory outbox (read by tests) and logs only a masked notice.
    Refused in prod by Settings validation."""

    def __init__(self, maxlen: int = 200) -> None:
        self.outbox: deque[tuple[str, str]] = deque(maxlen=maxlen)

    async def send(self, to_e164: str, message: str) -> None:
        self.outbox.append((to_e164, message))
        log.info("sms queued to ****%s (%d chars)", to_e164[-4:], len(message))

    def last_to(self, to_e164: str) -> str | None:
        for to, msg in reversed(self.outbox):
            if to == to_e164:
                return msg
        return None
