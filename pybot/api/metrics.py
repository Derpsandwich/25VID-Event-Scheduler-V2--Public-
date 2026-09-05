"""Thread-safe metrics collection for the API server.

Every request is recorded against (method, path, status).  Snapshots feed the
/maintenance/health performance block and are also exported in response
headers for light-weight monitoring.
"""

from __future__ import annotations

import time
from collections import Counter, deque
from threading import Lock
from typing import Any


class MetricsCollector:
    """In-memory request metrics with bounded history."""

    SLOTS = 1000

    def __init__(self) -> None:
        self._lock = Lock()
        self._total = 0
        self._errors = 0
        self._by_route: Counter[tuple[str, str]] = Counter()
        self._latencies: deque[float] = deque(maxlen=self.SLOTS)
        self._started = time.monotonic()

    def started_at(self) -> float:
        return self._started

    def record(self, method: str, path: str, status: int, latency_ms: float) -> None:
        with self._lock:
            self._total += 1
            if status >= 500:
                self._errors += 1
            self._by_route[(method, path)] += 1
            self._latencies.append(latency_ms)

    def snapshot(self) -> dict[str, Any]:
        """Return current counters used by the health endpoint."""
        with self._lock:
            total = self._total
            errors = self._errors
            by_route = dict(self._by_route)
            recent = list(self._latencies)
            uptime = time.monotonic() - self._started

        avg_ms = (sum(recent) / len(recent)) if recent else 0.0
        error_rate = (errors / total * 100.0) if total else 0.0
        rps = (total / uptime) if uptime > 0 else 0.0

        return {
            "requestsTotal": total,
            "requestsPerMinute": round(rps * 60.0, 2),
            "averageProcessingTimeMs": round(avg_ms, 2),
            "errorRatePercentage": round(error_rate, 2),
            "uptimeSeconds": round(uptime, 2),
            "routes": [{"path": path, "method": method, "count": count} for (method, path), count in sorted(by_route.items())],
        }