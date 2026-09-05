"""Shared mutable state for all API blueprints.

Registered as ``app.extensions["api"]`` by :func:`pybot.api.server.create_app`
so every route can read registries, limits, maintenance mode and the live bot
context without passing globals around.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .auth import TierLimiter
from .context import ApiContext
from .metrics import MetricsCollector
from .registry import AgentRegistry, BatchRegistry, ExperimentRegistry

DEFAULT_SCOPE_FEATURES = ("ai-endpoints", "agents", "copilot-labs", "database", "webhooks")


@dataclass(slots=True)
class MaintenanceState:
    """Current maintenance-mode configuration."""

    mode: str = "none"  # none | read-only | full-shutdown | limited-functionality | degraded-performance
    scope_servers: list[str] = field(default_factory=lambda: ["all"])
    scope_features: list[str] = field(default_factory=lambda: list(DEFAULT_SCOPE_FEATURES))
    user_notification: str = ""
    activated_at: str = ""
    mode_id: str = ""
    active: bool = False

    def apply(self, payload: dict[str, Any]) -> dict[str, Any]:
        mode = payload.get("mode", "read-only")
        scope = payload.get("scope", {}) or {}
        scope_servers = scope.get("servers") or ["all"]
        scope_features = scope.get("features") or list(DEFAULT_SCOPE_FEATURES)
        self.mode = mode if mode in {"read-only", "full-shutdown", "limited-functionality", "degraded-performance"} else "read-only"
        self.scope_servers = list(scope_servers)
        self.scope_features = list(scope_features)
        self.user_notification = str((payload.get("messaging") or {}).get("userNotification", "") or "")
        self.activated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.mode_id = f"mnt_{time.strftime('%Y%m%d%H%M%S')}"
        self.active = True
        return {
            "modeId": self.mode_id,
            "activationTime": self.activated_at,
            "affects": {"servers": len(self.scope_servers), "users": "all" if "all" in self.scope_servers else "selected"},
            "rollbackPlan": "POST /api/maintenance/mode with {\"mode\": \"none\"} reverts to normal operation.",
        }


@dataclass(slots=True)
class ApiState:
    """Bundle of live state handed to each blueprint."""

    context: ApiContext
    metrics: MetricsCollector
    tiers: TierLimiter
    token_tiers: dict[str, str]
    experiments: ExperimentRegistry = field(default_factory=ExperimentRegistry)
    agents: AgentRegistry = field(default_factory=AgentRegistry)
    batches: BatchRegistry = field(default_factory=BatchRegistry)
    maintenance: MaintenanceState = field(default_factory=MaintenanceState)
    external_base_url: str = "https://bot-api.example.com"

    def tier_for(self, token: str) -> str:
        return self.token_tiers.get(token, "standard")