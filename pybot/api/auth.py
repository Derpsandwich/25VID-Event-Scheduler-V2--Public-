"""Authentication and tiered rate limiting for the API server.

Tokens are loaded from settings:

* ``BOT_API_TOKEN``  - primary token (premium tier, 500 req/min)
* ``BOT_API_TOKENS`` - optional ``tier:token`` CSV list (standard / premium /
  enterprise).  Enterprise tier is never rate limited.

Only a configured token may reach the endpoints; unauthenticated requests get
a standardised ``401`` error payload.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Any

from ..config import SETTINGS

STANDARD_RATE = 100
PREMIUM_RATE = 500
ENTERPRISE_RATE: int | None = None
WINDOW_SECONDS = 60.0


def _parse_tokens() -> dict[str, str]:
    """Return a mapping of token -> tier."""
    tokens: dict[str, str] = {}
    primary = (SETTINGS.api_token or "").strip()
    if primary:
        tokens[primary] = "premium"
    for entry in (os.getenv("BOT_API_TOKENS", "") or "").split(","):
        entry = (entry or "").strip()
        if not entry:
            continue
        tier, _, token = entry.partition(":")
        tier = (tier or "standard").strip().lower()
        token = token.strip()
        if token:
            tokens[token] = tier
    return tokens


class TierLimiter:
    """Sliding-window rate limiter keyed by authenticated token."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._history: dict[str, deque[float]] = {}

    def limit_for(self, tier: str) -> int | None:
        if tier == "enterprise":
            return ENTERPRISE_RATE
        if tier == "premium":
            return PREMIUM_RATE
        return STANDARD_RATE

    def allow(self, token: str, tier: str) -> tuple[bool, int, int]:
        """Check a request; returns (allowed, remaining, retry_seconds)."""
        limit = self.limit_for(tier)
        if limit is None:
            return True, 0, 0
        now = time.monotonic()
        window_start = now - WINDOW_SECONDS
        with self._lock:
            history = self._history.setdefault(token, deque())
            while history and history[0] < window_start:
                history.popleft()
            remaining = max(0, limit - len(history))
            if len(history) >= limit:
                retry = max(0.0, history[-1] - window_start) if history else 0.0
                return False, 0, int(retry) + 1
            history.append(now)
            return True, remaining - 1, 0

    def remaining(self, token: str, tier: str) -> int | None:
        """Return requests still allowed for the token (None when unlimited)."""
        limit = self.limit_for(tier)
        if limit is None:
            return None
        now = time.monotonic()
        window_start = now - WINDOW_SECONDS
        with self._lock:
            history = self._history.setdefault(token, deque())
            while history and history[0] < window_start:
                history.popleft()
            return max(0, limit - len(history))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {token: len(window) for token, window in self._history.items()}