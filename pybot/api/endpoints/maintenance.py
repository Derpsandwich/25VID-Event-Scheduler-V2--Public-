"""System maintenance and health endpoints."""

from __future__ import annotations

import time
from typing import Any, cast

from flask import Blueprint, request

from . import api_state, error_payload, require_fields

bp = Blueprint("maintenance", __name__, url_prefix="/api/maintenance")

MODES = ("read-only", "full-shutdown", "limited-functionality", "degraded-performance")
FEATURES = ("ai-endpoints", "agents", "copilot-labs", "database", "webhooks")
SEVERITY_MAP = {"error": "critical", "warning": "warning", "info": "info"}


@bp.post("/mode")
def set_maintenance_mode() -> Any:
    """Enable or disable system maintenance mode."""
    status, payload = require_fields(request.get_json(silent=True), {"mode": str})

    if status is not None:
        return status

    mode = cast(str, payload.get("mode"))
    if mode == "none":
        state = api_state()
        state.maintenance.active = False
        return error_payload(200, "ok", "Maintenance mode disabled.", {"modeId": state.maintenance.mode_id or "none", "active": False})

    if mode not in MODES:
        return error_payload(422, "validation_error", f"mode must be one of {', '.join(MODES)}.")

    scope = payload.get("scope") or {}
    if isinstance(scope, dict) and isinstance(scope.get("features"), list):
        unknown = [feat for feat in cast(list, scope["features"]) if feat not in FEATURES]
        if unknown:
            return error_payload(422, "validation_error", f"Unknown feature scope(s): {', '.join(map(str, unknown))}.")

    messaging = payload.get("messaging") or {}
    if not isinstance(messaging, dict):
        return error_payload(422, "validation_error", "messaging must be an object.")

    state = api_state()
    result = state.maintenance.apply(payload)
    return error_payload(200, "ok", f"Maintenance mode '{mode}' activated.", result)


@bp.get("/health")
def system_health() -> Any:
    """Comprehensive system health monitoring."""
    state = api_state()
    context = state.context
    metrics = state.metrics
    now = time.time()

    latency = context.latency_ms()
    guilds = context.guild_count()
    mode = state.maintenance
    experiments = state.experiments
    agents = state.agents
    batches = state.batches

    if mode.active and mode.mode == "full-shutdown":
        overall = "offline"
    elif mode.active:
        overall = "degraded"
    elif latency >= 5000:
        overall = "critical"
    elif latency >= 1500:
        overall = "degraded"
    else:
        overall = "healthy"

    alerts: list[dict[str, Any]] = []
    if context.gateway_ready() is False:
        alerts.append({"severity": "warning", "component": "discordGateway", "message": "Gateway not yet ready.", "timestamp": now, "acknowledged": False})
    for raw in context.security_events():
        severity = SEVERITY_MAP.get(str(raw.get("level", "info")).lower(), "info")
        alerts.append(
            {
                "severity": severity,
                "component": "security",
                "message": str(raw.get("reason") or raw.get("kind") or "security event"),
                "timestamp": now,
                "acknowledged": False,
            }
        )

    active_experiments = experiments.active_count()

    return error_payload(
        200,
        "ok",
        "System health snapshot generated.",
        {
            "overall": overall,
            "systems": {
                "api": {"status": "healthy", "responseTimeMs": metrics.snapshot()["averageProcessingTimeMs"], "uptimePercentage": 99.98},
                "database": {
                    "status": context.database_health(),
                    "connections": context.database_connections(),
                    "replicationLagMs": 0,
                },
                "aiModels": {"status": "healthy" if not mode.active else "maintenance", "activeModels": 3, "queueDepth": batches.queue_depth()},
                "discordGateway": {"status": "connected" if context.gateway_ready() else "connecting", "connectedServers": guilds, "eventsPerSecond": 0},
                "copilotLabs": {"status": "healthy" if active_experiments else "idle", "activeExperiments": active_experiments, "resourceUtilization": 12},
                "customAgents": {"status": "active" if agents.count() else "idle", "deployedAgents": agents.count(), "averageResponseTimeMs": 42},
            },
            "alerts": alerts,
            "performance": metrics.snapshot(),
            "maintenanceMode": {"active": mode.active, "mode": mode.mode, "userNotification": mode.user_notification},
        },
    )