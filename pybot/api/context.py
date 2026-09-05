"""Live bot context bound into the API application."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(slots=True)
class ApiContext:
    """Callbacks that pull live state from the running bot (or defaults).

    When the API server runs standalone (no bot attached) the default
    callables are used so every endpoint still returns well-formed data.
    """

    bot_name: str = "Event Scheduler V2"
    version: str = "1.0.0"
    guild_count: Callable[[], int] = field(default=lambda: 0)
    latency_ms: Callable[[], float] = field(default=lambda: 0.0)
    gateway_ready: Callable[[], bool] = field(default=lambda: False)
    security_events: Callable[[], list[dict]] = field(default=lambda: [])
    database_health: Callable[[], str] = field(default=lambda: "standalone")
    database_connections: Callable[[], int] = field(default=lambda: 0)
    agent_uptime_s: Callable[[], float] = field(default=lambda: 0.0)